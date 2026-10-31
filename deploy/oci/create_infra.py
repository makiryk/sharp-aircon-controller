"""OCI Always Free 上に sharp-aircon-controller 用のネットワークと VM を作る（冪等）。

使い方（OCI CLI の venv の Python で実行。~/.oci/config の DEFAULT を使う）:
    C:\\oci\\Scripts\\python.exe deploy/oci/create_infra.py [--ssh-pubkey ~/.ssh/id_ed25519_oci.pub]

作るもの（同名があれば再利用する）:
    VCN aircon-vcn 10.0.0.0/16 / IGW / 既定ルート表に 0.0.0.0/0 / 既定セキュリティリスト
    （22/tcp、500・4500/udp、ICMP 3-4 だけ受ける）/ 公開サブネット 10.0.0.0/24 /
    VM aircon（A1.Flex 2 OCPU・12GB。容量不足ならリトライの後 E2.1.Micro）/ 予約済み公開 IP
結果は deploy/secrets/oci_state.json（git の管理外）に書く。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import oci

NAME = "aircon"
VCN_CIDR = "10.0.0.0/16"
SUBNET_CIDR = "10.0.0.0/24"
A1 = "VM.Standard.A1.Flex"
MICRO = "VM.Standard.E2.1.Micro"
STATE = Path(__file__).resolve().parents[1] / "secrets" / "oci_state.json"


def log(msg: str) -> None:
    print(msg, flush=True)


def first(items, **attrs):
    for it in items:
        if all(getattr(it, k) == v for k, v in attrs.items()):
            return it
    return None


def wait(client, get, ocid, state):
    return oci.wait_until(client, get(ocid), "lifecycle_state", state, max_wait_seconds=900).data


def ensure_network(vn, comp):
    pager = oci.pagination.list_call_get_all_results
    vcn = first(pager(vn.list_vcns, comp).data, display_name=f"{NAME}-vcn", lifecycle_state="AVAILABLE")
    if not vcn:
        log("VCN を作成")
        vcn = vn.create_vcn(oci.core.models.CreateVcnDetails(
            compartment_id=comp, cidr_blocks=[VCN_CIDR], display_name=f"{NAME}-vcn", dns_label=NAME)).data
        vcn = wait(vn, vn.get_vcn, vcn.id, "AVAILABLE")

    igw = first(pager(vn.list_internet_gateways, comp, vcn_id=vcn.id).data, lifecycle_state="AVAILABLE")
    if not igw:
        log("インターネットゲートウェイを作成")
        igw = vn.create_internet_gateway(oci.core.models.CreateInternetGatewayDetails(
            compartment_id=comp, vcn_id=vcn.id, is_enabled=True, display_name=f"{NAME}-igw")).data
        igw = wait(vn, vn.get_internet_gateway, igw.id, "AVAILABLE")

    rt = vn.get_route_table(vcn.default_route_table_id).data
    if not any(r.destination == "0.0.0.0/0" for r in rt.route_rules):
        log("既定ルートを追加")
        vn.update_route_table(rt.id, oci.core.models.UpdateRouteTableDetails(route_rules=rt.route_rules + [
            oci.core.models.RouteRule(destination="0.0.0.0/0", destination_type="CIDR_BLOCK",
                                      network_entity_id=igw.id)]))

    M = oci.core.models

    def udp(port):
        return M.IngressSecurityRule(protocol="17", source="0.0.0.0/0",
                                     udp_options=M.UdpOptions(destination_port_range=M.PortRange(min=port, max=port)))

    ingress = [
        M.IngressSecurityRule(protocol="6", source="0.0.0.0/0",
                              tcp_options=M.TcpOptions(destination_port_range=M.PortRange(min=22, max=22))),
        udp(500),
        udp(4500),
        M.IngressSecurityRule(protocol="1", source="0.0.0.0/0", icmp_options=M.IcmpOptions(type=3, code=4)),
    ]
    egress = [M.EgressSecurityRule(protocol="all", destination="0.0.0.0/0")]
    vn.update_security_list(vcn.default_security_list_id, M.UpdateSecurityListDetails(
        ingress_security_rules=ingress, egress_security_rules=egress))
    log("セキュリティリスト: 22/tcp, 500/udp, 4500/udp, ICMP 3-4 のみ許可")

    subnet = first(pager(vn.list_subnets, comp, vcn_id=vcn.id).data, display_name=f"{NAME}-public",
                   lifecycle_state="AVAILABLE")
    if not subnet:
        log("公開サブネットを作成")
        subnet = vn.create_subnet(M.CreateSubnetDetails(
            compartment_id=comp, vcn_id=vcn.id, cidr_block=SUBNET_CIDR, display_name=f"{NAME}-public",
            dns_label="pub", prohibit_public_ip_on_vnic=False)).data
        subnet = wait(vn, vn.get_subnet, subnet.id, "AVAILABLE")
    return vcn, subnet


def ubuntu_image(cc, comp, shape):
    imgs = cc.list_images(comp, operating_system="Canonical Ubuntu", operating_system_version="24.04",
                          shape=shape, sort_by="TIMECREATED", sort_order="DESC").data
    imgs = [i for i in imgs if "Minimal" not in i.display_name]
    if not imgs:
        raise SystemExit(f"Ubuntu 24.04 のイメージが見つからない: {shape}")
    return imgs[0]


def find_instance(cc, comp):
    for i in oci.pagination.list_call_get_all_results(cc.list_instances, comp, display_name=NAME).data:
        if i.lifecycle_state not in ("TERMINATED", "TERMINATING"):
            return i
    return None


def launch(cc, comp, ad, subnet, pubkey, shape, attempts, interval):
    M = oci.core.models
    img = ubuntu_image(cc, comp, shape)
    details = M.LaunchInstanceDetails(
        compartment_id=comp, availability_domain=ad, display_name=NAME, shape=shape,
        shape_config=M.LaunchInstanceShapeConfigDetails(ocpus=2, memory_in_gbs=12) if shape == A1 else None,
        source_details=M.InstanceSourceViaImageDetails(image_id=img.id, boot_volume_size_in_gbs=50),
        create_vnic_details=M.CreateVnicDetails(subnet_id=subnet.id, assign_public_ip=False, hostname_label=NAME),
        metadata={"ssh_authorized_keys": pubkey})
    for n in range(1, attempts + 1):
        try:
            log(f"{shape} を起動（{n}/{attempts}）: {img.display_name}")
            return cc.launch_instance(details).data
        except oci.exceptions.ServiceError as e:
            if "capacity" not in e.message.lower() and e.status not in (429, 500):
                raise
            log(f"  容量不足・混雑: {e.message}")
            if n < attempts:
                time.sleep(interval)
    return None


def ensure_public_ip(cc, vn, comp, inst):
    att = cc.list_vnic_attachments(comp, instance_id=inst.id).data[0]
    pip = vn.list_private_ips(vnic_id=att.vnic_id).data[0]
    try:
        cur = vn.get_public_ip_by_private_ip_id(
            oci.core.models.GetPublicIpByPrivateIpIdDetails(private_ip_id=pip.id)).data
        return pip.ip_address, cur.ip_address
    except oci.exceptions.ServiceError as e:
        if e.status != 404:
            raise
    free = [p for p in vn.list_public_ips("REGION", comp, lifetime="RESERVED").data
            if p.display_name == f"{NAME}-ip" and not p.assigned_entity_id]
    if free:
        log("既存の予約済み公開 IP を割り当て")
        pub = vn.update_public_ip(free[0].id, oci.core.models.UpdatePublicIpDetails(private_ip_id=pip.id)).data
    else:
        log("予約済み公開 IP を作成して割り当て")
        pub = vn.create_public_ip(oci.core.models.CreatePublicIpDetails(
            compartment_id=comp, lifetime="RESERVED", display_name=f"{NAME}-ip", private_ip_id=pip.id)).data
    pub = oci.wait_until(vn, vn.get_public_ip(pub.id), "lifecycle_state", "ASSIGNED", max_wait_seconds=300).data
    return pip.ip_address, pub.ip_address


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ssh-pubkey", default="~/.ssh/id_ed25519_oci.pub")
    ap.add_argument("--a1-attempts", type=int, default=30)
    ap.add_argument("--a1-interval", type=int, default=120)
    ap.add_argument("--no-fallback", action="store_true", help="A1 が取れなくても E2.1.Micro にしない")
    a = ap.parse_args()

    cfg = oci.config.from_file()
    comp = cfg["tenancy"]
    cc, vn, idn = (oci.core.ComputeClient(cfg), oci.core.VirtualNetworkClient(cfg),
                   oci.identity.IdentityClient(cfg))
    pubkey = Path(os.path.expanduser(a.ssh_pubkey)).read_text().strip()

    vcn, subnet = ensure_network(vn, comp)
    inst = find_instance(cc, comp)
    if inst:
        log(f"既存の VM を使う: {inst.shape} {inst.lifecycle_state}")
    else:
        ad = idn.list_availability_domains(comp).data[0].name
        inst = launch(cc, comp, ad, subnet, pubkey, A1, a.a1_attempts, a.a1_interval)
        if not inst and not a.no_fallback:
            time.sleep(120)  # A1 のリトライ直後は 429 になりやすいので空ける
            inst = launch(cc, comp, ad, subnet, pubkey, MICRO, 5, 120)
        if not inst:
            raise SystemExit("VM を作れなかった（容量不足）。時間をおいて再実行する")
    inst = wait(cc, cc.get_instance, inst.id, "RUNNING")
    private_ip, public_ip = ensure_public_ip(cc, vn, comp, inst)

    STATE.parent.mkdir(parents=True, exist_ok=True)
    state = {"instance_id": inst.id, "shape": inst.shape, "private_ip": private_ip, "public_ip": public_ip,
             "vcn_cidr": VCN_CIDR, "subnet_cidr": SUBNET_CIDR}
    STATE.write_text(json.dumps(state, indent=2), encoding="utf-8")
    log(json.dumps(state, indent=2))


if __name__ == "__main__":
    sys.exit(main())
