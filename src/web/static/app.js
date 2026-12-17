/* Canvas coordinates are metres; sensor IDW uses p=2 and exact-point sampling. */
'use strict';
const $ = id => document.getElementById(id);
const canvas = $('floor-map'), ctx = canvas.getContext('2d');
let layout, snapshot, selected, dragging, viewport, dirty = false, heatDirty = true;
const heat = document.createElement('canvas'), heatCtx = heat.getContext('2d');
let noticeTimer;
const modes = {other:'おまかせ',unknown:'不明',cool:'冷房',heat:'暖房',dry:'除湿',fan:'送風',auto:'自動',horizontal:'水平',lower:'下向き',upper:'上向き',silent:'静音',low:'弱',med:'中',high:'強'};
const fmt = n => Number.isFinite(n) ? n.toFixed(1) : '—';
// ---- 表示モードと高さの共通定義（2D / 2.5D 鳥瞰 / 3D 空間で共有） ----
let viewMode='2d';
const HEIGHT_PRESETS={floor:.2,seating:.8,standing:1.5,ceiling:2.3},LEVEL_JA={floor:'床面',seating:'着座',standing:'立位',ceiling:'天井'};
const WALL_H=2.5;
// 家具の高さ [z0, z1] と色。窓は壁面の開口として床から浮かせる
const FURN={sofa:{z0:0,h:.8,c:'#5b7c99'},table:{z0:0,h:.72,c:'#9b7b5b'},bed:{z0:0,h:.55,c:'#7d8fb3'},desk:{z0:0,h:.72,c:'#8a7356'},window:{z0:.9,h:2.1,c:'#8dd9ee'},other:{z0:0,h:.6,c:'#6f8291'}};
// 機器本体の寸法（幅・奥行・高さ m）と色
const DEV={sharp_aircon:{w:.8,d:.25,h:.3,c:'#8ee5dc',label:'AC'},sharp_air_purifier:{w:.38,d:.25,h:.62,c:'#d4dce7',label:'AP'},default:{w:.14,d:.14,h:.1,c:'#ffda8c',label:'S'}};
const devSpec=d=>DEV[d.type]||DEV.default;
const devH=d=>Number.isFinite(d.height_meters)?d.height_meters:(HEIGHT_PRESETS[d.height_level]??.8);
// 本体は設置高さを中心に置き、床にめり込む場合だけ床面から立ち上げる
function bodyRange(d){const s=devSpec(d),z0=Math.max(0,devH(d)-s.h/2);return [z0,z0+s.h];}
const furnSpec=f=>FURN[f.type]||FURN.other;
const levelFor=m=>m<.5?'floor':m<1.15?'seating':m<1.9?'standing':'ceiling';
const fmtH=m=>`${Math.round(m*100)/100}m`;
const isDeviceItem=it=>!!it&&!!layout?.devices?.includes(it);
// 気流の吹き出し方向（平面の角度）・速さ・上下の傾き（rad）
function flowParams(d,unit,time){
  const pitch={horizontal:-4,upper:8,lower:-32,auto:-14+Math.sin(time/1800)*12}[unit?.air_direction??'auto']??-14;
  return {base:d.blow_direction_deg??90,speed:{silent:.35,low:.5,med:.8,high:1.2,auto:.7}[unit?.air_volume]??.7,pitch:pitch*Math.PI/180};
}
function notice(message, error=false) {
  $('notice').textContent=message; $('notice').classList.toggle('error',error); $('notice').style.display='block';
  clearTimeout(noticeTimer); noticeTimer=setTimeout(()=>$('notice').style.display='none',6000);
}
async function api(path, body) {
  const response = await fetch(path, body === undefined ? {} : {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  if (!response.ok) { const data=await response.json().catch(()=>({})); if(data.outcome)return data; throw new Error(typeof data.detail==='string'?data.detail:`処理に失敗しました (${response.status})`); }
  return response.json();
}
async function busy(button, action) {button.disabled=true;try {await action();}catch(e){notice(e.message,true);}finally{button.disabled=false;}}
const ISO_C=Math.cos(Math.PI/6),ISO_S=Math.sin(Math.PI/6),ISO_KZ=.82;
function resize() {
  const box=canvas.getBoundingClientRect(), dpr=window.devicePixelRatio||1;
  if(box.width<10||box.height<10)return; // 3D 表示中などで非表示のときは寸法を保つ
  canvas.width=Math.round(box.width*dpr); canvas.height=Math.round(box.height*dpr);
  ctx.setTransform(dpr,0,0,dpr,0,0);
  if(!layout)return;
  const f=floorOf(),scale=Math.min((box.width-64)/f.width_meters,(box.height-64)/f.depth_meters);
  // 2.5D 鳥瞰: 床面の菱形と壁の高さ (WALL_H) が収まる倍率と原点
  const W=f.width_meters,D=f.depth_meters,s=Math.min((box.width-100)/((W+D)*ISO_C),(box.height-80)/((W+D)*ISO_S+WALL_H*ISO_KZ));
  viewport={scale,floor:f,x:(box.width-f.width_meters*scale)/2,y:(box.height-f.depth_meters*scale)/2,w:box.width,h:box.height,
    s,ox:box.width/2-(W-D)/2*ISO_C*s,oy:box.height/2-((W+D)*ISO_S-WALL_H*ISO_KZ)/2*s+8};
  heatDirty=true;
}
// 等角投影: isoX = ox + (x - y)·cos30°·s,  isoY = oy + (x + y)·sin30°·s − z·kz·s
function iso(x,y,z=0){const v=viewport;return [v.ox+(x-y)*ISO_C*v.s,v.oy+(x+y)*ISO_S*v.s-z*ISO_KZ*v.s];}
// 逆変換: 画面座標を高さ z の水平面上の (x, y) に戻す
function isoInverse(sx,sy,z=0){const v=viewport,a=(sx-v.ox)/(ISO_C*v.s),b=(sy-v.oy+z*ISO_KZ*v.s)/(ISO_S*v.s);return {x:(a+b)/2,y:(b-a)/2};}
const pxPerMeter=()=>viewMode==='iso'?viewport.s*ISO_C:viewport.scale;
const floorOf=()=>layout.floor||layout.room;
const roomsOf=()=>layout.rooms?.length?layout.rooms:[{id:'room_1',name:layout.room.name,x:0,y:0,width:layout.room.width_meters,depth:layout.room.depth_meters,zone:''}];
function point(x,y){return [viewport.x+x*viewport.scale,viewport.y+y*viewport.scale];}
function sensors() {
  return (snapshot?.sensors||[]).map(s=>{const d=layout.devices.find(d=>d.id===s.device_id);return {...s,x:d?.x??s.x,y:d?.y??s.y,zone:d?.zone??s.zone,h:d?devH(d):(s.height_meters??.8)};}).filter(s=>[s.x,s.y,s.temperature].every(Number.isFinite));
}
function idw(x,y, samples) {
  let total=0, weight=0;
  for(const s of samples){const d2=(x-s.x)**2+(y-s.y)**2;if(d2<1e-10)return s.temperature;const w=1/d2;total+=s.temperature*w;weight+=w;}
  return weight?total/weight:null;
}
function color(t){
  const stops=[[22,[58,129,246]],[24,[78,216,201]],[25,[119,211,126]],[27,[237,218,88]],[28,[237,100,81]]];
  if(t<=22)return stops[0][1];
  for(let i=1;i<stops.length;i++)if(t<=stops[i][0]){const [a,ca]=stops[i-1],[b,cb]=stops[i],f=(t-a)/(b-a);return ca.map((v,j)=>Math.round(v+(cb[j]-v)*f));}
  return stops.at(-1)[1];
}
// センサーの所属部屋を一意に決める。矩形内を優先し、矩形外のときだけ zone 一致で割り当てる
function roomForSensor(s,rooms){
  return rooms.find(r=>r.x<=s.x&&s.x<r.x+r.width&&r.y<=s.y&&s.y<r.y+r.depth)||(s.zone?rooms.find(r=>r.zone&&r.zone===s.zone):undefined);
}
function rebuildHeat(){
  const f=floorOf();heat.width=160;heat.height=Math.max(1,Math.round(160*f.depth_meters/f.width_meters));
  heatCtx.clearRect(0,0,heat.width,heat.height);heatDirty=false;
  const all=sensors();if(!all.length)return;
  const px=heat.width/f.width_meters,py=heat.height/f.depth_meters;
  const rooms=roomsOf();
  for(const room of rooms){
    // 部屋ごとに独立。zone 一致または矩形内のセンサーだけを母集団にし、隣室へ漏らさない
    const samples=all.filter(s=>roomForSensor(s,rooms)===room);
    if(!samples.length)continue;
    const x0=Math.max(0,Math.floor(room.x*px)),y0=Math.max(0,Math.floor(room.y*py)),x1=Math.min(heat.width,Math.ceil((room.x+room.width)*px)),y1=Math.min(heat.height,Math.ceil((room.y+room.depth)*py));
    const w=x1-x0,h=y1-y0;if(w<=0||h<=0)continue;
    const img=heatCtx.createImageData(w,h);
    for(let y=0;y<h;y++)for(let x=0;x<w;x++){const t=samples.length===1?samples[0].temperature:idw((x0+x+.5)/px,(y0+y+.5)/py,samples);img.data.set([...color(t),102],(y*w+x)*4);}
    const tmp=document.createElement('canvas');tmp.width=w;tmp.height=h;tmp.getContext('2d').putImageData(img,0,0);
    heatCtx.save();heatCtx.beginPath();heatCtx.rect(x0,y0,w,h);heatCtx.clip();heatCtx.drawImage(tmp,x0,y0);heatCtx.restore();
  }
}
function text(value,x,y,color='#e6edf4',size=11){ctx.fillStyle=color;ctx.font=`${size}px system-ui`;ctx.fillText(value,x,y);}
function render(time){
  requestAnimationFrame(render);if(!layout)return;
  if(viewMode==='3d'){render3D(time);return;}
  if(!viewport)return;
  if(viewMode==='iso')renderIso(time);else render2D(time);
}
function render2D(time){
  const v=viewport,r=floorOf(),w=r.width_meters*v.scale,h=r.depth_meters*v.scale;
  ctx.clearRect(0,0,v.w,v.h);ctx.save();ctx.beginPath();ctx.rect(v.x,v.y,w,h);ctx.clip();
  ctx.fillStyle='#1a2935';ctx.fillRect(v.x,v.y,w,h);
  for(const room of layout.rooms||[]){const [rx,ry]=point(room.x,room.y);ctx.fillStyle='#21374a';ctx.fillRect(rx,ry,room.width*v.scale,room.depth*v.scale);}
  if($('heatmap').checked){if(heatDirty)rebuildHeat();ctx.drawImage(heat,v.x,v.y,w,h);}
  ctx.strokeStyle='#b4cee21c';ctx.lineWidth=1;ctx.beginPath();
  const step=Math.max(r.grid_size,r.width_meters/200,r.depth_meters/200);
  for(let x=0;x<=r.width_meters;x+=step){let [px]=point(x,0);ctx.moveTo(px,v.y);ctx.lineTo(px,v.y+h);}
  for(let y=0;y<=r.depth_meters;y+=step){let [,py]=point(0,y);ctx.moveTo(v.x,py);ctx.lineTo(v.x+w,py);}ctx.stroke();
  for(const room of layout.rooms||[]){const [rx,ry]=point(room.x,room.y);ctx.strokeStyle=selected===room?'#8affdf':'#4f7390';ctx.lineWidth=selected===room?3:1.5;ctx.strokeRect(rx,ry,room.width*v.scale,room.depth*v.scale);text(room.name,rx+8,ry+16,'#7fb0cf',12);if(selected===room){ctx.fillStyle='#8affdf';for(const [hx,hy] of Object.values(roomCorners(room))){const [px,py]=point(hx,hy);ctx.fillRect(px-4,py-4,8,8);}}}
  ctx.lineCap='round';for(const wall of layout.walls||[]){const sel=selected===wall,[ax,ay]=point(wall.x1,wall.y1),[bx,by]=point(wall.x2,wall.y2);ctx.strokeStyle=sel?'#ffd700':'#506e87';ctx.lineWidth=Math.max(4,Math.min(6,(wall.thickness||.1)*v.scale))+(sel?2:0);ctx.beginPath();ctx.moveTo(ax,ay);ctx.lineTo(bx,by);ctx.stroke();if(sel){ctx.fillStyle='#ffd700';ctx.strokeStyle='#17232f';ctx.lineWidth=1;for(const [hx,hy] of [[ax,ay],[bx,by]]){ctx.fillRect(hx-5,hy-5,10,10);ctx.strokeRect(hx-5,hy-5,10,10);}}}ctx.lineCap='butt';
  for(const f of layout.furniture){const [x,y]=point(f.x,f.y),fw=f.width*v.scale,fh=f.depth*v.scale;ctx.fillStyle=f.type==='window'?'#8dd9ee99':'#283b4be0';ctx.strokeStyle=selected===f?'#ffd700':f.is_human_presence_zone?'#70c9b7':'#7f95a7';ctx.lineWidth=selected===f?3:1;ctx.beginPath();ctx.roundRect(x,y,fw,fh,Math.min(9,fw/3,fh/3));ctx.fill();ctx.stroke();if(selected===f){ctx.strokeStyle='#17232f';ctx.lineWidth=1;ctx.beginPath();ctx.roundRect(x-3,y-3,fw+6,fh+6,Math.min(11,fw/3+3,fh/3+3));ctx.stroke();}if(f.type==='sofa'){ctx.strokeRect(x+5,y+5,Math.max(1,fw-10),Math.max(1,fh/3));}text(f.name,x+7,y+Math.min(fh-5,fh/2+5));}
  if(snapshot&&$('airflow').checked){
    const offsets={horizontal:0,upper:-18,lower:28,auto:Math.sin(time/1800)*20};
    for(const d of layout.devices.filter(d=>d.type==='sharp_aircon')){const unit=unitFor(d.id);if(!unit?.is_on)continue;const base=(d.blow_direction_deg??90)+(offsets[unit.air_direction??'auto']??0),speed={silent:.35,low:.5,med:.8,high:1.2,auto:.7}[unit.air_volume]??.7;
      for(let i=0;i<36;i++){const progress=((time/2600*speed+i/36)%1),angle=(base+(i%5-2)*9)*Math.PI/180,distance=progress*2.6;const [x,y]=point(d.x+Math.sin(angle)*distance,d.y-Math.cos(angle)*distance);ctx.strokeStyle=`rgba(152,242,236,${(1-progress)*.7})`;ctx.lineWidth=2;ctx.beginPath();ctx.moveTo(x,y);ctx.lineTo(x-Math.sin(angle)*10,y+Math.cos(angle)*10);ctx.stroke();}
    }
  }
  for(const d of layout.devices){const [x,y]=point(d.x,d.y);ctx.fillStyle=d.type==='sharp_aircon'?'#8ee5dc':d.type==='sharp_air_purifier'?'#d4dce7':'#ffda8c';ctx.strokeStyle=selected===d?'#ffd700':'#17232f';ctx.lineWidth=3;ctx.beginPath();ctx.roundRect(x-12,y-12,24,24,6);ctx.fill();ctx.stroke();if(selected===d){ctx.strokeStyle='#ffd700';ctx.lineWidth=2;ctx.beginPath();ctx.roundRect(x-17,y-17,34,34,10);ctx.stroke();ctx.strokeStyle='#17232f';ctx.lineWidth=1;ctx.beginPath();ctx.roundRect(x-19,y-19,38,38,12);ctx.stroke();}text(d.type==='sharp_aircon'?'AC':d.type==='sharp_air_purifier'?'AP':'S',x-8,y+4,'#13242e',10);text(`↑${fmtH(devH(d))}`,x-14,y+27,selected===d?'#ffd700':'#91a6b9',9);}
  // Badges remain inside the room, including for devices at the wall.
  for(const s of sensors()){const [x,y]=point(s.x,s.y),bx=Math.min(Math.max(x+17,v.x+3),v.x+w-106),by=Math.min(Math.max(y-27,v.y+3),v.y+h-28);ctx.fillStyle='#101c2aee';ctx.beginPath();ctx.roundRect(bx,by,103,25,6);ctx.fill();text(`${fmt(s.temperature)}℃ / ${Math.round(s.humidity)}%`,bx+6,by+17);}
  ctx.restore();ctx.strokeStyle='#7a95a6';ctx.lineWidth=2;ctx.strokeRect(v.x,v.y,w,h);text('0 m',v.x,v.y-12,'#91a6b9');text(`${r.width_meters} m`,v.x+w-30,v.y-12,'#91a6b9');text(`${r.depth_meters} m`,v.x+4,v.y+h+20,'#91a6b9');
}
// ================= 2.5D アイソメトリック鳥瞰 =================
function shade(hex,k,a=1){const n=parseInt(hex.slice(1,7),16),c=[n>>16&255,n>>8&255,n&255].map(v=>Math.min(255,Math.round(v*k)));return `rgba(${c[0]},${c[1]},${c[2]},${a})`;}
function isoPath(pts){ctx.beginPath();pts.forEach(([x,y],i)=>i?ctx.lineTo(x,y):ctx.moveTo(x,y));ctx.closePath();}
const rectFoot=(x,y,w,d)=>[[x,y],[x+w,y],[x+w,y+d],[x,y+d]];
// 中心 (cx, cy)、向き ang°（吹き出し方向。0°=−y、90°=+x）の回転した矩形
function rotFoot(cx,cy,w,d,ang){const a=ang*Math.PI/180,fx=Math.sin(a),fy=-Math.cos(a),rx=Math.cos(a),ry=Math.sin(a),hw=w/2,hd=d/2;
  return [[cx-rx*hw-fx*hd,cy-ry*hw-fy*hd],[cx+rx*hw-fx*hd,cy+ry*hw-fy*hd],[cx+rx*hw+fx*hd,cy+ry*hw+fy*hd],[cx-rx*hw+fx*hd,cy-ry*hw+fy*hd]];}
// 凸な角柱: 視点（+x,+y 側の上方）に向く側面と上面だけを描く
function isoPrism(foot,z0,z1,color,{alpha=1,stroke='#0b141c',lw=1}={}){
  const cx=foot.reduce((s,p)=>s+p[0],0)/foot.length,cy=foot.reduce((s,p)=>s+p[1],0)/foot.length;
  for(let i=0;i<foot.length;i++){const a=foot[i],b=foot[(i+1)%foot.length];let nx=b[1]-a[1],ny=a[0]-b[0];if(nx*((a[0]+b[0])/2-cx)+ny*((a[1]+b[1])/2-cy)<0){nx=-nx;ny=-ny;}const l=Math.hypot(nx,ny)||1;nx/=l;ny/=l;if(nx+ny<=1e-6)continue;
    isoPath([iso(a[0],a[1],z0),iso(b[0],b[1],z0),iso(b[0],b[1],z1),iso(a[0],a[1],z1)]);ctx.fillStyle=shade(color,.6+.2*(nx-ny),alpha);ctx.fill();ctx.strokeStyle=stroke;ctx.lineWidth=lw;ctx.stroke();}
  isoPath(foot.map(([x,y])=>iso(x,y,z1)));ctx.fillStyle=shade(color,1.08,alpha);ctx.fill();ctx.strokeStyle=stroke;ctx.lineWidth=lw;ctx.stroke();
}
function badge(str,x,y,border='#67dfcb',fg='#e6edf4'){ctx.font='600 10px system-ui';const w=ctx.measureText(str).width+10;ctx.fillStyle='#101c2aee';ctx.strokeStyle=border;ctx.lineWidth=1;ctx.beginPath();ctx.roundRect(x,y-9,w,17,5);ctx.fill();ctx.stroke();ctx.fillStyle=fg;ctx.fillText(str,x+5,y+3);return w;}
function renderIso(time){
  const v=viewport,f=floorOf(),W=f.width_meters,D=f.depth_meters;
  ctx.clearRect(0,0,v.w,v.h);
  // 奥の2面の壁（半透明）と、設置高さの目安線
  isoPath([iso(0,0,0),iso(W,0,0),iso(W,0,WALL_H),iso(0,0,WALL_H)]);ctx.fillStyle='#2a40532e';ctx.fill();ctx.strokeStyle='#4f739066';ctx.lineWidth=1;ctx.stroke();
  isoPath([iso(0,0,0),iso(0,D,0),iso(0,D,WALL_H),iso(0,0,WALL_H)]);ctx.fillStyle='#2a40533d';ctx.fill();ctx.stroke();
  ctx.setLineDash([3,5]);ctx.strokeStyle='#7fb0cf45';
  for(const z of Object.values(HEIGHT_PRESETS)){ctx.beginPath();ctx.moveTo(...iso(0,D,z));ctx.lineTo(...iso(0,0,z));ctx.lineTo(...iso(W,0,z));ctx.stroke();}
  ctx.setLineDash([]);
  // 高さの物差し（奥の角）
  {const [ax,ay]=iso(0,0,0),[bx,by]=iso(0,0,WALL_H);ctx.strokeStyle='#9fb6c8';ctx.lineWidth=1.5;ctx.beginPath();ctx.moveTo(ax,ay);ctx.lineTo(bx,by);ctx.stroke();
    for(let z=0;z<=WALL_H+1e-9;z+=.5){const [tx,ty]=iso(0,0,z);ctx.beginPath();ctx.moveTo(tx-4,ty);ctx.lineTo(tx+4,ty);ctx.stroke();text(`${z}`,tx+6,ty+4,'#91a6b9',9);}
    text('高さ m',bx-16,by-8,'#91a6b9',10);}
  // 床・部屋・ヒートマップ・グリッド
  isoPath(rectFoot(0,0,W,D).map(p=>iso(p[0],p[1])));ctx.fillStyle='#1a2935';ctx.fill();
  for(const room of layout.rooms||[]){isoPath(rectFoot(room.x,room.y,room.width,room.depth).map(p=>iso(p[0],p[1])));ctx.fillStyle='#21374a';ctx.fill();}
  if($('heatmap').checked){if(heatDirty)rebuildHeat();ctx.save();ctx.transform(ISO_C*v.s*W/heat.width,ISO_S*v.s*W/heat.width,-ISO_C*v.s*D/heat.height,ISO_S*v.s*D/heat.height,v.ox,v.oy);ctx.drawImage(heat,0,0);ctx.restore();}
  ctx.strokeStyle='#b4cee21c';ctx.lineWidth=1;ctx.beginPath();
  const step=Math.max(f.grid_size,W/200,D/200);
  for(let x=0;x<=W+1e-9;x+=step){ctx.moveTo(...iso(x,0));ctx.lineTo(...iso(x,D));}
  for(let y=0;y<=D+1e-9;y+=step){ctx.moveTo(...iso(0,y));ctx.lineTo(...iso(W,y));}ctx.stroke();
  for(const room of layout.rooms||[]){const sel=selected===room;isoPath(rectFoot(room.x,room.y,room.width,room.depth).map(p=>iso(p[0],p[1])));ctx.strokeStyle=sel?'#8affdf':'#4f7390';ctx.lineWidth=sel?3:1.5;ctx.stroke();
    const [nx,ny]=iso(room.x+.25,room.y+.25);text(room.name,nx-10,ny+6,'#7fb0cf',12);
    if(sel){ctx.fillStyle='#8affdf';for(const [hx,hy] of Object.values(roomCorners(room))){const [px,py]=iso(hx,hy);ctx.fillRect(px-4,py-4,8,8);}}}
  isoPath(rectFoot(0,0,W,D).map(p=>iso(p[0],p[1])));ctx.strokeStyle='#7a95a6';ctx.lineWidth=2;ctx.stroke();
  for(const [lv,z] of Object.entries(HEIGHT_PRESETS)){const [lx,ly]=iso(0,D,z);text(`${LEVEL_JA[lv]} ${z}m`,lx+6,ly-3,'#7fb0cf',10);}
  {const [wx,wy]=iso(W/2,D),[dx,dy]=iso(W,D/2);text(`幅 ${W} m`,wx-60,wy+22,'#91a6b9');text(`奥行 ${D} m`,dx+8,dy+22,'#91a6b9');}
  // 間仕切り壁（床の線＋半透明の立ち上がり）
  for(const wall of layout.walls||[]){const a=iso(wall.x1,wall.y1),b=iso(wall.x2,wall.y2),c=iso(wall.x2,wall.y2,WALL_H),d=iso(wall.x1,wall.y1,WALL_H);isoPath([a,b,c,d]);ctx.fillStyle='#506e8726';ctx.fill();ctx.strokeStyle=selected===wall?'#ffd700':'#506e87';ctx.lineWidth=selected===wall?4:3;ctx.beginPath();ctx.moveTo(...a);ctx.lineTo(...b);ctx.stroke();}
  // 家具（奥から順に）
  for(const fu of [...layout.furniture].sort((a,b)=>(a.x+a.width/2+a.y+a.depth/2)-(b.x+b.width/2+b.y+b.depth/2))){
    const s=furnSpec(fu),sel=selected===fu,opt={stroke:sel?'#ffd700':fu.is_human_presence_zone?'#70c9b7':'#0b141c',lw:sel?2.5:1},foot=rectFoot(fu.x,fu.y,fu.width,fu.depth);
    isoPath(foot.map(p=>iso(p[0],p[1])));ctx.fillStyle='#00000055';ctx.fill();
    if(fu.type==='table'||fu.type==='desk'){ctx.strokeStyle=shade(s.c,.5);ctx.lineWidth=2;const i=Math.min(.06,fu.width/4,fu.depth/4);for(const [lx,ly] of rectFoot(fu.x+i,fu.y+i,fu.width-2*i,fu.depth-2*i)){ctx.beginPath();ctx.moveTo(...iso(lx,ly,0));ctx.lineTo(...iso(lx,ly,s.h-.04));ctx.stroke();}isoPrism(foot,s.h-.05,s.h,s.c,opt);}
    else if(fu.type==='sofa'){isoPrism(foot,0,.42,s.c,opt);isoPrism(rectFoot(fu.x,fu.y,fu.width,Math.min(.22,fu.depth*.3)),.42,s.h,s.c,opt);}
    else if(fu.type==='bed'){isoPrism(foot,0,s.h,s.c,opt);isoPrism(rectFoot(fu.x+fu.width*.1,fu.y+.05,fu.width*.8,Math.min(.4,fu.depth*.2)),s.h,s.h+.1,'#e6edf4',opt);}
    else if(fu.type==='window')isoPrism(foot,s.z0,s.h,s.c,{...opt,alpha:.45});
    else isoPrism(foot,s.z0,s.h,s.c,opt);
    const [tx,ty]=iso(fu.x+fu.width/2,fu.y+fu.depth/2,s.h);ctx.font='11px system-ui';text(fu.name,tx-ctx.measureText(fu.name).width/2,ty+4);
  }
  const devs=[...layout.devices].sort((a,b)=>(a.x+a.y)-(b.x+b.y));
  // 機器: 床の影 → 垂直ドロップライン → 高さマーカー
  for(const d of devs){const sel=selected===d,[fx,fy]=iso(d.x,d.y,0),[mx,my]=iso(d.x,d.y,devH(d)),r=.22*v.s;
    ctx.fillStyle='#0000007a';ctx.beginPath();ctx.ellipse(fx,fy,r*1.22,r*.707,0,0,Math.PI*2);ctx.fill();ctx.strokeStyle=sel?'#ffd700':shade(devSpec(d).c,1,.6);ctx.lineWidth=1.5;ctx.stroke();
    ctx.beginPath();ctx.moveTo(fx-5,fy);ctx.lineTo(fx+5,fy);ctx.moveTo(fx,fy-3);ctx.lineTo(fx,fy+3);ctx.stroke();
    ctx.setLineDash([4,4]);ctx.strokeStyle=sel?'#ffd700':'#cfe1eecc';ctx.lineWidth=sel?2:1.3;ctx.beginPath();ctx.moveTo(fx,fy);ctx.lineTo(mx,my);ctx.stroke();ctx.setLineDash([]);}
  // 気流（設置高さから吹き出し、風向に応じて下降・上昇）
  if(snapshot&&$('airflow').checked){
    for(const d of layout.devices.filter(d=>d.type==='sharp_aircon')){const unit=unitFor(d.id);if(!unit?.is_on)continue;const {base,speed,pitch}=flowParams(d,unit,time),H=devH(d);
      const at=(ang,dist)=>iso(d.x+Math.sin(ang)*dist,d.y-Math.cos(ang)*dist,Math.max(.05,Math.min(WALL_H,H-.1+Math.tan(pitch)*dist-.05*dist*dist)));
      for(let i=0;i<36;i++){const progress=((time/2600*speed+i/36)%1),ang=(base+(i%5-2)*9)*Math.PI/180,dist=.15+progress*2.6;const [ax,ay]=at(ang,Math.max(0,dist-.22)),[bx,by]=at(ang,dist);
        ctx.strokeStyle=`rgba(152,242,236,${(1-progress)*.75})`;ctx.lineWidth=2;ctx.beginPath();ctx.moveTo(ax,ay);ctx.lineTo(bx,by);ctx.stroke();}}
  }
  // 機器本体（設置高さに浮かせる）と高さバッジ
  const readings=new Map(sensors().map(s=>[s.device_id,s]));
  for(const d of devs){const s=devSpec(d),sel=selected===d,[z0,z1]=bodyRange(d),H=devH(d),ang=d.type==='sharp_aircon'?(d.blow_direction_deg??90):0;
    isoPrism(rotFoot(d.x,d.y,s.w,s.d,ang),z0,z1,s.c,{stroke:sel?'#ffd700':'#17232f',lw:sel?2.5:1});
    if(d.type==='sharp_aircon'){const a=ang*Math.PI/180,fx=Math.sin(a),fy=-Math.cos(a);if(fx+fy>0){const cx=d.x+fx*s.d/2,cy=d.y+fy*s.d/2;ctx.strokeStyle='#203342';ctx.lineWidth=2;ctx.beginPath();ctx.moveTo(...iso(cx-Math.cos(a)*s.w*.4,cy-Math.sin(a)*s.w*.4,z0+.06));ctx.lineTo(...iso(cx+Math.cos(a)*s.w*.4,cy+Math.sin(a)*s.w*.4,z0+.06));ctx.stroke();}}
    const [mx,my]=iso(d.x,d.y,H);ctx.fillStyle=sel?'#ffd700':'#ffffff';ctx.beginPath();ctx.arc(mx,my,2.5,0,Math.PI*2);ctx.fill();
    const [tx,ty]=iso(d.x,d.y,z1);text(s.label,tx-6,ty+4,'#13242e',9);
    const bx=tx+12,by=ty-10;badge(`${fmtH(H)}${sel?` · ${LEVEL_JA[d.height_level]||''}`:''}`,bx,by,sel?'#ffd700':s.c);
    const r=readings.get(d.id);if(r)badge(`${fmt(r.temperature)}℃ / ${Math.round(r.humidity)}%`,bx,by+19,'#3b5060');
  }
}
// 画面座標 → 高さ z の水平面上の位置（2D では床面と同じ）
function locationOf(event,z=0){const rect=canvas.getBoundingClientRect(),sx=event.clientX-rect.left,sy=event.clientY-rect.top;if(viewMode==='iso')return isoInverse(sx,sy,z);return {x:(sx-viewport.x)/viewport.scale,y:(sy-viewport.y)/viewport.scale};}
function pxSegDist(px,py,ax,ay,bx,by){const dx=bx-ax,dy=by-ay,l=dx*dx+dy*dy,t=l?Math.max(0,Math.min(1,((px-ax)*dx+(py-ay)*dy)/l)):0;return Math.hypot(px-(ax+t*dx),py-(ay+t*dy));}
const segDist=(x,y,w)=>pxSegDist(x,y,w.x1,w.y1,w.x2,w.y2);
const isWall=item=>!!item&&(layout.walls||[]).includes(item);
const inRect=(p,x,y,w,d)=>p.x>=x&&p.x<=x+w&&p.y>=y&&p.y<=y+d;
// クリック位置の対象を探す。z はドラッグで動かす水平面の高さ（掴んだ点がカーソルに追従する）
function pick(e){
  const rooms=[...(layout.rooms||[])].reverse();
  if(viewMode!=='iso'){const p=locationOf(e),radius=18/viewport.scale;
    const item=[...layout.devices].reverse().find(d=>Math.hypot(d.x-p.x,d.y-p.y)<radius)||[...(layout.walls||[])].reverse().find(w=>segDist(p.x,p.y,w)<Math.max(8/viewport.scale,(w.thickness||.1)/2))||[...layout.furniture].reverse().find(f=>inRect(p,f.x,f.y,f.width,f.depth))||rooms.find(r=>inRect(p,r.x,r.y,r.width,r.depth));
    return {item,p,z:0};}
  const rect=canvas.getBoundingClientRect(),sx=e.clientX-rect.left,sy=e.clientY-rect.top;
  for(const d of [...layout.devices].sort((a,b)=>(b.x+b.y)-(a.x+a.y))){const [z0,z1]=bodyRange(d),zc=(z0+z1)/2,[bx,by]=iso(d.x,d.y,zc),[fx,fy]=iso(d.x,d.y,0);
    if(Math.hypot(sx-bx,sy-by)<20)return {item:d,p:isoInverse(sx,sy,zc),z:zc};
    if(Math.hypot(sx-fx,sy-fy)<12)return {item:d,p:isoInverse(sx,sy,0),z:0};}
  for(const f of [...layout.furniture].sort((a,b)=>(b.x+b.width/2+b.y+b.depth/2)-(a.x+a.width/2+a.y+a.depth/2))){const s=furnSpec(f);
    for(const z of [s.h,(s.z0+s.h)/2,s.z0,0]){const q=isoInverse(sx,sy,z);if(inRect(q,f.x,f.y,f.width,f.depth))return {item:f,p:q,z};}}
  for(const w of [...(layout.walls||[])].reverse()){const [ax,ay]=iso(w.x1,w.y1,0),[bx,by]=iso(w.x2,w.y2,0),[cx,cy]=iso(w.x1,w.y1,WALL_H/2),[dx,dy]=iso(w.x2,w.y2,WALL_H/2);if(pxSegDist(sx,sy,ax,ay,bx,by)<8||pxSegDist(sx,sy,cx,cy,dx,dy)<8)return {item:w,p:isoInverse(sx,sy,0),z:0};}
  const p=isoInverse(sx,sy,0);return {item:rooms.find(r=>inRect(p,r.x,r.y,r.width,r.depth)),p,z:0};
}
function selectItem(item){selected=item;if(!item){$('selection').hidden=true;return;}if(item.type==='sharp_aircon')syncAirconSelect(item);showSelection();}
function markDirty(){dirty=true;heatDirty=true;$('save').textContent='レイアウト保存 • 未保存';}
function clampItem(item){const f=floorOf();item.x=Math.max(0,Math.min(f.width_meters-(item.width?Math.min(item.width,f.width_meters):0),item.x));item.y=Math.max(0,Math.min(f.depth_meters-(item.depth?Math.min(item.depth,f.depth_meters):0),item.y));}
const HANDLE_PX=20,MIN_ROOM=1;
function roomCorners(r){return {nw:[r.x,r.y],ne:[r.x+r.width,r.y],sw:[r.x,r.y+r.depth],se:[r.x+r.width,r.y+r.depth]};}
function handleAt(p){if(!isRoomItem(selected))return null;const rad=HANDLE_PX/pxPerMeter();for(const [k,[cx,cy]] of Object.entries(roomCorners(selected)))if(Math.abs(p.x-cx)<=rad&&Math.abs(p.y-cy)<=rad)return k;return null;}
const inRoom=(r,x,y,w=0,d=0)=>x>=r.x-1e-9&&y>=r.y-1e-9&&x+w<=r.x+r.width+1e-9&&y+d<=r.y+r.depth+1e-9;
canvas.addEventListener('pointerdown',e=>{
  if(!viewport||!layout||activeTab!=='settings')return;
  if(isWall(selected)&&viewMode!=='iso'){const p0=locationOf(e),rad=HANDLE_PX/pxPerMeter(),w=selected,e1=Math.hypot(p0.x-w.x1,p0.y-w.y1),e2=Math.hypot(p0.x-w.x2,p0.y-w.y2);if(Math.min(e1,e2)<=rad){dragging={id:e.pointerId,item:w,mode:'wallend',end:e1<=e2?1:2,z:0};canvas.setPointerCapture(e.pointerId);return;}}
  const corner=handleAt(locationOf(e));
  if(corner){const r=selected;dragging={id:e.pointerId,item:r,mode:'resize',corner,right:r.x+r.width,bottom:r.y+r.depth,z:0};canvas.setPointerCapture(e.pointerId);return;}
  const {item:hit,p,z}=pick(e);
  if(!hit){selectItem(null);return;}selected=hit;if(hit.type==='sharp_aircon')syncAirconSelect(hit);if(isWall(hit)){dragging={id:e.pointerId,item:hit,mode:'wall',px:p.x,py:p.y,o:{...hit},z:0};canvas.setPointerCapture(e.pointerId);showSelection();return;}
  dragging={id:e.pointerId,dx:p.x-hit.x,dy:p.y-hit.y,item:hit,mode:'move',z};
  if(isRoomItem(hit)){dragging.sx=hit.x;dragging.sy=hit.y;dragging.children=[...layout.devices.filter(d=>inRoom(hit,d.x,d.y)),...layout.furniture.filter(f=>inRoom(hit,f.x,f.y,f.width,f.depth))].map(c=>({c,x:c.x,y:c.y}));}
  canvas.setPointerCapture(e.pointerId);showSelection();
});
canvas.addEventListener('pointermove',e=>{
  if(!viewport||!layout)return;const p=locationOf(e,dragging?.z||0);
  if(!dragging){if(isWall(selected)){const rad=HANDLE_PX/pxPerMeter(),w=selected;canvas.style.cursor=Math.min(Math.hypot(p.x-w.x1,p.y-w.y1),Math.hypot(p.x-w.x2,p.y-w.y2))<=rad?'crosshair':segDist(p.x,p.y,w)<Math.max(8/viewport.scale,(w.thickness||.1)/2)?'move':'';return;}const c=handleAt(p);canvas.style.cursor=c?(c==='nw'||c==='se'?'nwse-resize':'nesw-resize'):(isRoomItem(selected)&&inRoom(selected,p.x,p.y)?'move':'');return;}
  if(e.pointerId!==dragging.id)return;const d=dragging.item,f=floorOf(),r1=v=>Math.round(v*10)/10;
  if(dragging.mode==='wallend'){const cl=(v,m)=>Math.max(0,Math.min(m,v)),k=dragging.end;d['x'+k]=r1(cl(p.x,f.width_meters));d['y'+k]=r1(cl(p.y,f.depth_meters));markDirty();return;}
  if(dragging.mode==='wall'){const o=dragging.o;let ddx=r1(p.x-dragging.px),ddy=r1(p.y-dragging.py);ddx=Math.max(-Math.min(o.x1,o.x2),Math.min(f.width_meters-Math.max(o.x1,o.x2),ddx));ddy=Math.max(-Math.min(o.y1,o.y2),Math.min(f.depth_meters-Math.max(o.y1,o.y2),ddy));d.x1=r1(o.x1+ddx);d.x2=r1(o.x2+ddx);d.y1=r1(o.y1+ddy);d.y2=r1(o.y2+ddy);markDirty();return;}
  if(dragging.mode==='resize'){const c=dragging.corner;
    if(c==='se'||c==='ne'){d.width=r1(Math.max(MIN_ROOM,Math.min(f.width_meters-d.x,p.x-d.x)));}else{const nx=r1(Math.max(0,Math.min(dragging.right-MIN_ROOM,p.x)));d.x=nx;d.width=r1(dragging.right-nx);}
    if(c==='se'||c==='sw'){d.depth=r1(Math.max(MIN_ROOM,Math.min(f.depth_meters-d.y,p.y-d.y)));}else{const ny=r1(Math.max(0,Math.min(dragging.bottom-MIN_ROOM,p.y)));d.y=ny;d.depth=r1(dragging.bottom-ny);}
    markDirty();return;}
  d.x=r1(p.x-dragging.dx);d.y=r1(p.y-dragging.dy);clampItem(d);
  if(dragging.children){const ddx=d.x-dragging.sx,ddy=d.y-dragging.sy;for(const o of dragging.children){o.c.x=r1(o.x+ddx);o.c.y=r1(o.y+ddy);clampItem(o.c);}}
  markDirty();
});
function stopDrag(){if(dragging){dragging=null;showSelection();}}
canvas.addEventListener('pointerup',stopDrag);canvas.addEventListener('pointercancel',stopDrag);canvas.addEventListener('lostpointercapture',stopDrag);
const isRoomItem=item=>!!item&&(layout.rooms||[]).includes(item);
function showSelection(){if(!selected)return;$('selection').hidden=false;const wl=isWall(selected);$('common-fields').hidden=wl;$('apply-item').hidden=wl;$('wall-fields').hidden=!wl;
  if(wl){$('furniture-fields').hidden=true;$('room-fields').hidden=true;$('device-fields').hidden=true;$('selected-title').textContent='壁を選択中';$('wall-thickness').value=selected.thickness??.1;$('wall-length').textContent=`長さ ${Math.hypot(selected.x2-selected.x1,selected.y2-selected.y1).toFixed(1)} m`;return;}
$('selected-title').textContent=selected.name;$('item-name').value=selected.name;$('item-x').value=selected.x;$('item-y').value=selected.y;const isRoom=isRoomItem(selected),furniture='width'in selected;$('furniture-fields').hidden=!furniture;$('furniture-flags').hidden=isRoom;$('room-fields').hidden=!isRoom;$('device-fields').hidden=furniture;
  if(isRoom){$('item-width').value=selected.width;$('item-depth').value=selected.depth;$('item-zone').value=selected.zone||'';}
  else if(furniture){$('item-width').value=selected.width;$('item-depth').value=selected.depth;$('human-zone').checked=selected.is_human_presence_zone;$('solar-zone').checked=selected.has_solar_radiation;}
  else{$('item-height').value=selected.height_level;const hm=devH(selected);$('item-height-m').value=hm;$('item-height-range').value=hm;$('item-angle').value=selected.blow_direction_deg??90;$('primary-human').checked=selected.is_primary_human_point;$('device-zone').value=selected.zone||'';}
}
// 設置高さはスライダー・数値の入力で即時にマップへ反映する（区分は高さから自動で選ぶ。区分を選ぶと既定の高さにする）
function liveHeight(m,src){
  if(!isDeviceItem(selected)||!Number.isFinite(m))return;m=Math.round(Math.max(0,Math.min(3,m))*100)/100;selected.height_meters=m;
  if(src!=='level'){selected.height_level=levelFor(m);$('item-height').value=selected.height_level;}
  if(src!=='number')$('item-height-m').value=m;if(src!=='range')$('item-height-range').value=m;markDirty();
}
$('item-height').addEventListener('change',()=>{if(!isDeviceItem(selected))return;selected.height_level=$('item-height').value;liveHeight(HEIGHT_PRESETS[selected.height_level],'level');});
$('item-height-range').addEventListener('input',e=>liveHeight(Number(e.target.value),'range'));
$('item-height-m').addEventListener('input',e=>{const n=Number(e.target.value);if(e.target.value.trim()!==''&&n>=0&&n<=3)liveHeight(n,'number');});
$('apply-item').onclick=()=>{if(!selected)return;const x=Number($('item-x').value),y=Number($('item-y').value),width=Number($('item-width').value),depth=Number($('item-depth').value);if(!Number.isFinite(x)||!Number.isFinite(y)||('width'in selected&&(!(width>0)||!(depth>0))))return notice('有効な座標・サイズを入力してください',true);
  const hmText=$('item-height-m').value.trim(),hm=Number(hmText);if(!('width'in selected)&&(hmText===''||!(hm>=0&&hm<=3)))return notice('設置高さは 0〜3 m で指定してください',true);Object.assign(selected,{name:$('item-name').value,x,y});if(isRoomItem(selected)){const oldZone=selected.zone||'',zone=$('item-zone').value.trim();Object.assign(selected,{width,depth,zone});if(zone!==oldZone)layout.devices.forEach(d=>{if(selected.x<=d.x&&d.x<selected.x+selected.width&&selected.y<=d.y&&d.y<selected.y+selected.depth)d.zone=zone;});}else if('width'in selected)Object.assign(selected,{width,depth,is_human_presence_zone:$('human-zone').checked,has_solar_radiation:$('solar-zone').checked});else{const level=$('item-height').value;Object.assign(selected,{height_level:level,height_meters:Math.round(hm*100)/100,blow_direction_deg:Number($('item-angle').value),is_primary_human_point:$('primary-human').checked,zone:$('device-zone').value.trim()});}clampItem(selected);markDirty();showSelection();};
$('delete-room').onclick=()=>{
  if(!isRoomItem(selected))return;
  if(layout.rooms.length<=1){notice('最後の1部屋は削除できません',true);return;}
  if(!confirm(`部屋「${selected.name}」を削除しますか？\n※中の機器や家具は削除されずフロアに残ります。`))return;
  layout.rooms=layout.rooms.filter(r=>r!==selected);
  selected=null;$('selection').hidden=true;markDirty();rebuildHeat();
  notice('部屋を削除しました');
};
$('resize-room').onclick=()=>{const w=Number($('room-width').value),d=Number($('room-depth').value);if(!Number.isFinite(w)||!Number.isFinite(d)||w<1||d<1||w>50||d>50)return notice('部屋サイズは1〜50mで指定してください',true);{const rs=layout.rooms||[],ws=layout.walls||[];const mw=Math.max(0,...rs.map(r=>r.x+r.width),...ws.flatMap(k=>[k.x1,k.x2])),md=Math.max(0,...rs.map(r=>r.y+r.depth),...ws.flatMap(k=>[k.y1,k.y2]));if(rs.some(r=>r.x+r.width>w||r.y+r.depth>d)||ws.some(k=>k.x1>w||k.x2>w||k.y1>d||k.y2>d))return notice(`部屋や壁が収まるサイズ（最小 ${Math.ceil(mw*10)/10}m × ${Math.ceil(md*10)/10}m）を指定してください`,true);}const f=floorOf();f.width_meters=w;f.depth_meters=d;layout.room.width_meters=w;layout.room.depth_meters=d;if(layout.rooms?.length===1)Object.assign(layout.rooms[0],{x:0,y:0,width:w,depth:d});[...layout.furniture,...layout.devices].forEach(clampItem);resize();markDirty();};
$('add-furniture').onclick=()=>{if(!layout)return;const type=$('furniture-type'),item={id:`furniture_${Date.now()}`,type:type.value,name:type.selectedOptions[0].textContent,x:1,y:1,width:1.2,depth:.8,is_human_presence_zone:false,has_solar_radiation:false};layout.furniture.push(item);clampItem(item);selected=item;showSelection();markDirty();};
$('add-room').onclick=()=>{if(!layout)return;layout.rooms=layout.rooms||[];let n=layout.rooms.length+1;while(layout.rooms.some(r=>r.id===`room_${n}`))n++;const room={id:`room_${n}`,name:`部屋${n}`,x:0,y:0,width:4,depth:4,zone:`room_${n}`};layout.rooms.push(room);clampItem(room);selected=room;showSelection();markDirty();};
$('add-wall').onclick=()=>{if(!layout)return;layout.walls=layout.walls||[];const f=floorOf(),len=Math.min(2,f.width_meters),x1=Math.round(Math.max(0,(f.width_meters-len)/2)*10)/10,y=Math.round(f.depth_meters/2*10)/10;const wall={id:`wall_${Date.now()}`,x1,y1:y,x2:Math.round((x1+len)*10)/10,y2:y,thickness:.12};layout.walls.push(wall);selected=wall;showSelection();markDirty();};
$('wall-thickness').addEventListener('input',e=>{if(!isWall(selected))return;const n=Number(e.target.value);if(e.target.value.trim()!==''&&n>=.02&&n<=1){selected.thickness=n;markDirty();}});
$('delete-wall').onclick=()=>{if(!isWall(selected))return;if(!confirm('選択中の壁を削除しますか？'))return;layout.walls=layout.walls.filter(w=>w!==selected);selected=null;$('selection').hidden=true;markDirty();notice('壁を削除しました');};
$('delete-furniture').onclick=()=>{const i=layout.furniture.indexOf(selected);if(i<0)return;layout.furniture.splice(i,1);selected=null;$('selection').hidden=true;markDirty();notice('家具を削除しました');};
document.addEventListener('keydown',e=>{
  if(e.key==='Escape'){selected=null;$('selection').hidden=true;return;}
  if((e.key==='Delete'||e.key==='Backspace')&&selected&&!['INPUT','TEXTAREA','SELECT'].includes(e.target.tagName)){
    if(layout.furniture.includes(selected)){e.preventDefault();$('delete-furniture').click();}
    else if(isRoomItem(selected)){e.preventDefault();$('delete-room').click();}
    else if(isWall(selected)){e.preventDefault();$('delete-wall').click();}
  }
});
$('selection').addEventListener('keydown',e=>{if(e.key==='Enter'&&e.target.tagName==='INPUT'&&e.target.type!=='checkbox'){e.preventDefault();$('apply-item').click();}});
function loadHousehold(){const h=layout.household||{};for(const [key,id] of [['has_baby','has-baby'],['has_pets','has-pets'],['has_elderly','has-elderly']])$(id).checked=!!h[key];$('household-notes').value=h.notes||'';}
function readHousehold(){return {has_baby:$('has-baby').checked,has_pets:$('has-pets').checked,has_elderly:$('has-elderly').checked,notes:$('household-notes').value.trim()||null};}
for(const id of ['has-baby','has-pets','has-elderly','household-notes'])$(id).addEventListener('input',()=>{if(layout){layout.household=readHousehold();markDirty();}});
function loadLocation(){const l=layout.location||{};$('postal-code').value=l.postal_code||'';showLocation(l);}
function showLocation(l){const el=$('location-result');if(!l||l.latitude==null||l.longitude==null){el.textContent='未設定（外気・天気は使いません）';return;}el.textContent=`${l.prefecture||''}${l.city||''}（緯度 ${Number(l.latitude).toFixed(4)} / 経度 ${Number(l.longitude).toFixed(4)}）`;}
$('lookup-location').onclick=()=>busy($('lookup-location'),async()=>{const postal=$('postal-code').value.trim();if(!postal)return notice('郵便番号を入力してください',true);const r=await api(`/api/location/lookup?postal=${encodeURIComponent(postal)}`);layout.location={postal_code:r.postal,city:r.city,prefecture:r.prefecture,latitude:r.lat,longitude:r.lon};$('postal-code').value=`${r.postal.slice(0,3)}-${r.postal.slice(3)}`;showLocation(layout.location);markDirty();notice('住所を取得しました。「レイアウト保存」で確定してください');});
function weatherIcon(code){if(code==null)return '🌡️';if(code<=1)return '☀️';if(code===2)return '⛅';if(code===3)return '☁️';if(code<=48)return '🌫️';if(code<=67||(code>=80&&code<=82))return '🌧️';if(code<=77||code===85||code===86)return '❄️';return '⛈️';}
function showOutdoor(w){const el=$('outdoor-weather');if(!w){el.hidden=true;el.textContent='';return;}const place=(layout?.location?.city)||w.location_name||'';const parts=[`${weatherIcon(w.weather_code)} ${place} ${w.weather_name||''}`.replace(/\s+/g,' ').trim(),`${fmt(w.temperature)}℃`,`湿度 ${fmt(w.humidity)}%`];if(w.pop!=null)parts.push(`雨確率 ${w.pop}%`);el.textContent=parts.join(' ');el.title=[w.apparent_temperature!=null?`体感 ${fmt(w.apparent_temperature)}℃`:'',w.temp_max!=null&&w.temp_min!=null?`最高 ${fmt(w.temp_max)}℃ / 最低 ${fmt(w.temp_min)}℃`:''].filter(Boolean).join(' ・ ');el.hidden=false;}
$('save').onclick=()=>busy($('save'),async()=>{const data=await api('/api/layout',layout);layout=data;loadHousehold();loadLocation();feedbackRoomPicker();selected=null;$('selection').hidden=true;dirty=false;$('save').textContent='レイアウト保存';$('room-title').textContent=layout.room.name;heatDirty=true;notice('レイアウトを保存しました');await poll();});
// 複数台のエアコン: snapshot.aircons を選択肢にし、表示と手動操作の対象を切り替える
const aircons=()=>snapshot?.aircons?.length?snapshot.aircons:(snapshot?.aircon?[snapshot.aircon]:[]);
// 構成台数（レイアウト）で複数台かを判断する。応答した台数で判断すると、1台が欠けたときに取り違える
const configuredAircons=()=>(layout?.devices||[]).filter(d=>d.type==='sharp_aircon').length;
// 状態は ID の一致だけで引く（欠測の機器に別の機器の状態を当てない）。ID の無い旧形式の単一台だけ例外
const unitFor=id=>aircons().find(a=>a.device_id===id)||(configuredAircons()<=1&&aircons().length===1&&!aircons()[0].device_id?aircons()[0]:null);
function airconPicker(){let sel=$('aircon-select');if(!sel){sel=document.createElement('select');sel.id='aircon-select';sel.setAttribute('aria-label','対象のエアコン');sel.onchange=()=>{const d=(layout?.devices||[]).find(d=>d.type==='sharp_aircon'&&(d.device_id||d.id)===sel.value);if(d){selected=d;showSelection();}lastStatus&&updateStatus(lastStatus);};$('aircon-state').before(sel);}
  const units=aircons().length?aircons():(layout?.devices||[]).filter(d=>d.ha_entities?.climate).map(d=>({device_id:d.id,name:d.name,stale:true})),keep=sel.value,ids=JSON.stringify(units.map(a=>[a.device_id,a.name,a.ip_address,a.stale]));if(sel.dataset.ids!==ids){sel.replaceChildren(...units.map(a=>{const o=document.createElement('option');o.value=a.device_id??'';o.textContent=(a.name||a.device_id||a.ip_address||'エアコン')+(a.stale?' (未接続)':'');return o;}));sel.dataset.ids=ids;if(units.some(a=>(a.device_id??'')===keep))sel.value=keep;}
  sel.hidden=configuredAircons()<2;return units.find(a=>(a.device_id??'')===sel.value)||units[0];}
let lastStatus=null,lastSynced='';
function syncAirconSelect(d){const sel=$('aircon-select');if(!sel)return;const id=d.device_id||d.id;if([...sel.options].some(o=>o.value===id)&&sel.value!==id){sel.value=id;lastStatus&&updateStatus(lastStatus);}}
// 手動操作フォームを対象エアコンの現在値に合わせる（変化があったときだけ。入力途中の値を3秒ごとに潰さない）
function syncControlForm(unit,id){if(!unit)return;const direction=$('control-form').elements.air_direction;const supported=unit.air_direction!=null;direction.disabled=!supported;let unsupported=direction.querySelector('[data-unsupported]');if(!supported&&!unsupported){unsupported=document.createElement('option');unsupported.value='';unsupported.textContent='非対応';unsupported.dataset.unsupported='true';direction.prepend(unsupported);}if(supported&&unsupported)unsupported.remove();const vals={power:unit.is_on?'on':'off',mode:unit.mode_known===false?'keep':unit.operation_mode,target_temperature:unit.target_temperature||26,air_volume:unit.air_volume||'auto',air_direction:supported?unit.air_direction:''};const key=id+'|'+JSON.stringify(vals);if(key===lastSynced)return;lastSynced=key;const form=$('control-form');for(const [name,v]of Object.entries(vals)){const el=form.elements[name];if(!el||v==null)continue;if(el.tagName==='SELECT'&&![...el.options].some(o=>o.value===String(v))){if(name==='mode')el.value='keep';continue;}el.value=v;}}
let autoControlEnabled, autoControlPending=false, autoControlRevision=0;
function syncAutoControl(enabled){
  if(typeof enabled!=='boolean')return;
  autoControlEnabled=enabled;
  $('auto-control').checked=enabled;
  $('auto-control').disabled=autoControlPending;
  $('auto-control-label').textContent=`AI自動制御: ${enabled?'稼働中':'停止中'}`;
  $('auto-paused').hidden=enabled;
  document.querySelector('.ai-card').classList.toggle('is-paused',!enabled);
}
$('auto-control').onchange=async()=>{
  const enabled=$('auto-control').checked;
  autoControlPending=true;autoControlRevision++;$('auto-control').disabled=true;
  try{const result=await api('/api/ai/control',{enabled});syncAutoControl(result.auto_control_enabled);notice(result.auto_control_enabled?'リアルタイムAI制御を再開しました':'リアルタイムAI制御を停止しました');}
  catch(e){syncAutoControl(autoControlEnabled);notice(e.message,true);}
  finally{autoControlPending=false;autoControlRevision++;$('auto-control').disabled=false;}
};
async function pollAutoControl(){const revision=autoControlRevision;try{const result=await api('/api/ai/control');if(!autoControlPending&&revision===autoControlRevision)syncAutoControl(result.enabled);}catch{}}
function updateStatus(data){lastStatus=data;snapshot=data.snapshot;heatDirty=true;const s=snapshot,a=airconPicker();syncControlForm(a,$('aircon-select')?.value||'');$('human-temp').textContent=fmt(s.human_zone_temp);$('human-humidity').textContent=`${fmt(s.human_zone_humidity)}%`;$('stratification').textContent=`${fmt(s.vertical_temp_diff)}℃`;$('di').textContent=fmt(s.human_zone_di);showOutdoor(s.outdoor_weather);$('power').textContent=a.stale?'OFF (未接続)':(a.is_on?'ON':'OFF');
  $('purifier-humidity-state').textContent='加湿状態: '+(s.air_purifier?.stale?'未接続':s.air_purifier?.humidifying==null?'不明':s.air_purifier.humidifying?'ON':'OFF');
  const dl=$('aircon-state');dl.replaceChildren();for(const [label,value]of [['プラズマクラスター',a.plasmacluster==null?'不明':a.plasmacluster?'ON':'OFF'],['状態',a.stale?'未接続 (オフライン)':'通信正常'],['モード',a.mode_known===false?'不明':(modes[a.operation_mode]||a.operation_mode)],['設定温度',a.target_temperature!=null?`${fmt(a.target_temperature)}℃`:'--'],['風量',modes[a.air_volume]||a.air_volume],['風向',modes[a.air_direction]||a.air_direction],['吸込温度',`${fmt(a.internal_temperature)}℃`]]){const dt=document.createElement('dt'),dd=document.createElement('dd');dt.textContent=label;dd.textContent=value;dl.append(dt,dd);}
  // 複数台では選択中の機器の判断だけを出す（他の機器の判断を取り違えない）。単一台は従来どおり。
  const multi=configuredAircons()>1,dec=multi?data.decisions?.[a?.device_id]:(data.decision||(a&&data.decisions?.[a.device_id]));
  if(dec){$('ai-message').textContent=dec.user_message_ja;$('ai-reasoning').textContent=dec.reasoning;}
  else if(multi){$('ai-message').textContent='このエアコンはまだ評価されていません';$('ai-reasoning').textContent='';}
  $('sensor-list').replaceChildren();for(const sensor of s.sensors){const div=document.createElement('div'),name=document.createElement('strong'),value=document.createElement('span');div.className='sensor';name.textContent=sensor.name;value.textContent=`${fmt(sensor.temperature)}℃ · ${fmt(sensor.humidity)}% · DI ${fmt(sensor.heat_index)}`;div.append(name,value);$('sensor-list').append(div);}$('updated').textContent=`測定 ${new Date(s.timestamp).toLocaleTimeString('ja-JP')}`;
}
async function poll(){const revision=autoControlRevision;await pollAutoControl();try{const data=await api('/api/status');if(!autoControlPending&&revision===autoControlRevision)syncAutoControl(data.auto_control_enabled);updateStatus(data);$('connection').textContent='● リアルタイム監視中';}catch(e){$('connection').textContent='接続エラー • 再試行中';$('updated').textContent='表示値は最終取得時点の値です';}}
$('tune').onclick=()=>busy($('tune'),async()=>{const feeling=document.querySelector('input[name=feeling]:checked')?.value;const result=await api('/api/ai/tune',{room:$('feedback-room').value||null,user_feedback:{feeling:feeling==='clear'?null:feeling,comment:$('feedback-comment').value.trim()||null}});if(!result.problem){document.querySelector('input[name=feeling][value=clear]').checked=true;$('feedback-comment').value='';}notice(result.problem?result.user_message:result.executed?'AI診断と制御を実行しました':'AI診断完了：設定を維持します',result.problem);await poll();});
function showWriteResult(r){
  const details=[r.outcome];
  if(r.failed.length)details.push('失敗 '+r.failed.join(', '));
  if(r.unknown.length)details.push('到達不明 '+r.unknown.join(', '));
  for(const [key,reason] of Object.entries(r.dropped))details.push(key+' '+reason);
  details.push(r.confirmed===null?'読み戻しなし':r.confirmed?'反映確認済み':'反映未確認');
  notice(r.message+'（'+details.join('、')+'）',!r.success);
}
{const note='HA 経由で停止中にモードだけを指定して起動することはできません。起動するときは電源 ON も指定してください';const form=$('control-form');form.elements.mode.title=note;const hint=document.createElement('small');hint.className='muted field-note';hint.id='mode-stop-hint';hint.textContent=note;form.querySelector('.fields').append(hint);}
async function featureControl(button,feature,value){await busy(button,async()=>{const id=feature==='plasmacluster'?$('aircon-select')?.value:null;const result=await api('/api/aircon/control'+(id?`?device_id=${encodeURIComponent(id)}`:''),{[feature]:value});showWriteResult(result);await poll();});}
document.querySelectorAll('[data-feature]').forEach(button=>button.onclick=()=>featureControl(button,button.dataset.feature,button.dataset.value));
$('apply-purifier-mode').onclick=e=>featureControl(e.currentTarget,'purifier_mode',$('purifier-mode').value);
$('control-form').onsubmit=e=>{e.preventDefault();busy(e.submitter,async()=>{const values=Object.fromEntries(new FormData(e.target));values.target_temperature=Number(values.target_temperature);const id=$('aircon-select')?.value;const result=await api('/api/aircon/control'+(id?`?device_id=${encodeURIComponent(id)}`:''),values.power==='off'&&layout?.devices.some(d=>d.ha_entities?.climate)?{power:'off'}:values);showWriteResult(result);await poll();});};
// ================= 3D 空間ビュー（Three.js r128 + OrbitControls） =================
// 座標: レイアウトの (x, y, 高さ z) → Three.js の (x, z, y)。ライブラリは 3D を初めて開いたときだけ CDN から読み込む
const THREE_URLS=['https://cdnjs.cloudflare.com/ajax/libs/three.js/r128/three.min.js','https://cdn.jsdelivr.net/npm/three@0.128.0/examples/js/controls/OrbitControls.js'];
let T=null,threeLoading=null;
function loadScript(src){return new Promise((resolve,reject)=>{const s=document.createElement('script');s.src=src;s.crossOrigin='anonymous';s.onload=resolve;s.onerror=()=>reject(new Error(src));document.head.append(s);});}
function ensureThree(){if(window.THREE?.OrbitControls)return Promise.resolve();return threeLoading??=(async()=>{if(!window.THREE)await loadScript(THREE_URLS[0]);if(!window.THREE.OrbitControls)await loadScript(THREE_URLS[1]);})().catch(e=>{threeLoading=null;throw e;});}
function init3D(){
  const el=$('three-container'),renderer=new THREE.WebGLRenderer({antialias:true});
  renderer.setPixelRatio(Math.min(2,window.devicePixelRatio||1));renderer.setClearColor(0x17232f);el.append(renderer.domElement);
  const scene=new THREE.Scene(),camera=new THREE.PerspectiveCamera(45,1,.05,300),controls=new THREE.OrbitControls(camera,renderer.domElement);
  controls.enableDamping=true;controls.dampingFactor=.08;controls.maxPolarAngle=Math.PI/2-.03;controls.minDistance=1;controls.maxDistance=80;
  scene.add(new THREE.HemisphereLight(0xdcefff,0x1a2935,.85));const sun=new THREE.DirectionalLight(0xffffff,.55);sun.position.set(8,14,10);scene.add(sun,new THREE.AmbientLight(0xffffff,.18));
  const root=new THREE.Group();scene.add(root);
  T={el,renderer,scene,camera,controls,root,raycaster:new THREE.Raycaster(),key:null,layoutRef:null,pickables:[],anchors:[],flows:[],heatTex:null,heatMesh:null,needsCamera:true,drag:null,down:null};
  new ResizeObserver(size3D).observe(el);size3D();
  // キャプチャ段階で先に判定し、機器・家具を掴んだときは OrbitControls の回転を止める
  el.addEventListener('pointerdown',down3D,{capture:true});el.addEventListener('pointermove',move3D);el.addEventListener('pointerup',up3D);el.addEventListener('pointercancel',up3D);
}
function size3D(){if(!T)return;const w=T.el.clientWidth,h=T.el.clientHeight;if(!w||!h)return;T.renderer.setSize(w,h);T.camera.aspect=w/h;T.camera.updateProjectionMatrix();}
function resetCamera(){if(!T||!layout)return;const f=floorOf(),W=f.width_meters,D=f.depth_meters,span=Math.max(W,D,3);
  T.camera.position.set(W/2+span*.62,span*.78+1.5,D/2+span*.95);T.controls.target.set(W/2,.8,D/2);T.controls.update();T.needsCamera=false;}
const mat3=(color,o={})=>new THREE.MeshStandardMaterial({color,roughness:.78,metalness:.05,...o});
function box3(w,h,d,material,x,y,z){const m=new THREE.Mesh(new THREE.BoxGeometry(w,h,d),material);m.position.set(x,y,z);return m;}
const edges3=(mesh,color)=>{mesh.add(new THREE.LineSegments(new THREE.EdgesGeometry(mesh.geometry),new THREE.LineBasicMaterial({color})));return mesh;};
function label3(str,{fg='#e6edf4',border='#67dfcb',h=.17}={}){
  const c=document.createElement('canvas'),g=c.getContext('2d'),px=30,font=`600 ${px}px system-ui, sans-serif`;g.font=font;
  c.width=Math.ceil(g.measureText(str).width)+px;c.height=Math.round(px*1.6);g.font=font;
  g.fillStyle='rgba(16,28,42,.9)';g.strokeStyle=border;g.lineWidth=4;g.beginPath();g.roundRect(2,2,c.width-4,c.height-4,12);g.fill();g.stroke();
  g.fillStyle=fg;g.textBaseline='middle';g.fillText(str,px/2,c.height/2+1);
  const tex=new THREE.CanvasTexture(c);tex.minFilter=THREE.LinearFilter;tex.generateMipmaps=false;
  const sp=new THREE.Sprite(new THREE.SpriteMaterial({map:tex,depthTest:false,transparent:true}));sp.scale.set(h*c.width/c.height,h,1);sp.renderOrder=20;return sp;
}
function dotTexture(){const c=document.createElement('canvas');c.width=c.height=64;const g=c.getContext('2d'),gr=g.createRadialGradient(32,32,0,32,32,32);gr.addColorStop(0,'rgba(255,255,255,1)');gr.addColorStop(.4,'rgba(255,255,255,.6)');gr.addColorStop(1,'rgba(255,255,255,0)');g.fillStyle=gr;g.fillRect(0,0,64,64);return new THREE.CanvasTexture(c);}
function disposeTree(obj){obj.traverse(o=>{o.geometry?.dispose();for(const m of [o.material].flat().filter(Boolean)){m.map?.dispose();m.dispose();}});}
// 位置 (x, y) 以外の変化で作り直す。位置は毎フレーム anchors から反映するのでドラッグ中も軽い
function key3D(){const f=floorOf();return JSON.stringify([f.width_meters,f.depth_meters,f.grid_size,layout.rooms,layout.walls,
  layout.furniture.map(o=>[o.id,o.type,o.name,o.width,o.depth,o.is_human_presence_zone]),layout.devices.map(d=>[d.id,d.type,d.height_meters,d.height_level,d.blow_direction_deg]),
  selected?.id??null,sensors().map(s=>[s.device_id,fmt(s.temperature),Math.round(s.humidity)])]);}
function build3D(){
  const {root}=T;while(root.children.length){const c=root.children[0];root.remove(c);disposeTree(c);}
  T.pickables=[];T.anchors=[];T.flows=[];
  const f=floorOf(),W=f.width_meters,D=f.depth_meters;
  const floor=new THREE.Mesh(new THREE.PlaneGeometry(W,D),mat3(0x1a2935));floor.rotation.x=-Math.PI/2;floor.position.set(W/2,0,D/2);root.add(floor);
  // 部屋: 床板（選択用）＋半透明の壁＋輪郭線
  const wallMat=mat3(0x8fb8d6,{transparent:true,opacity:.1,depthWrite:false,side:THREE.DoubleSide});
  for(const room of layout.rooms||[]){const sel=selected===room;
    const plate=new THREE.Mesh(new THREE.PlaneGeometry(room.width,room.depth),mat3(sel?0x27485a:0x21374a));plate.rotation.x=-Math.PI/2;plate.position.set(room.x+room.width/2,.002,room.y+room.depth/2);plate.userData.item=room;root.add(plate);T.pickables.push(plate);
    for(const [cx,cz,w,d] of [[room.x+room.width/2,room.y,room.width,.03],[room.x+room.width/2,room.y+room.depth,room.width,.03],[room.x,room.y+room.depth/2,.03,room.depth],[room.x+room.width,room.y+room.depth/2,.03,room.depth]])root.add(box3(w,WALL_H,d,wallMat,cx,WALL_H/2,cz));
    const outline=new THREE.LineSegments(new THREE.EdgesGeometry(new THREE.BoxGeometry(room.width,WALL_H,room.depth)),new THREE.LineBasicMaterial({color:sel?0x8affdf:0x4f7390,transparent:true,opacity:sel?1:.7}));outline.position.set(room.x+room.width/2,WALL_H/2,room.y+room.depth/2);root.add(outline);
    const name=label3(room.name,{border:sel?'#8affdf':'#4f7390',fg:'#7fb0cf',h:.22});name.position.set(room.x+room.width/2,WALL_H+.2,room.y+room.depth/2);root.add(name);}
  // ヒートマップ（2D と同じ推定画像を床に貼る）
  T.heatTex=new THREE.CanvasTexture(heat);T.heatTex.minFilter=THREE.LinearFilter;T.heatTex.generateMipmaps=false;heatDirty=true;
  T.heatMesh=new THREE.Mesh(new THREE.PlaneGeometry(W,D),new THREE.MeshBasicMaterial({map:T.heatTex,transparent:true,depthWrite:false}));T.heatMesh.rotation.x=-Math.PI/2;T.heatMesh.position.set(W/2,.004,D/2);root.add(T.heatMesh);
  {const pts=[],step=Math.max(f.grid_size||.5,W/200,D/200);for(let x=0;x<=W+1e-9;x+=step)pts.push(x,.006,0,x,.006,D);for(let z=0;z<=D+1e-9;z+=step)pts.push(0,.006,z,W,.006,z);
    const g=new THREE.BufferGeometry();g.setAttribute('position',new THREE.Float32BufferAttribute(pts,3));root.add(new THREE.LineSegments(g,new THREE.LineBasicMaterial({color:0xb4cee2,transparent:true,opacity:.13})));}
  for(const wall of layout.walls||[]){const len=Math.hypot(wall.x2-wall.x1,wall.y2-wall.y1);if(len<1e-6)continue;const m=box3(len,WALL_H,wall.thickness||.1,mat3(0x506e87,{transparent:true,opacity:.45}),(wall.x1+wall.x2)/2,WALL_H/2,(wall.y1+wall.y2)/2);m.rotation.y=-Math.atan2(wall.y2-wall.y1,wall.x2-wall.x1);root.add(m);}
  // 高さの物差し（原点の角）と、奥の壁に沿った設置高さの目安線
  {const ruler=new THREE.Mesh(new THREE.CylinderGeometry(.015,.015,WALL_H,8),mat3(0x9fb6c8));ruler.position.y=WALL_H/2;root.add(ruler);}
  for(const [lv,z] of Object.entries(HEIGHT_PRESETS)){const g=new THREE.BufferGeometry();g.setAttribute('position',new THREE.Float32BufferAttribute([0,z,D,0,z,0,W,z,0],3));root.add(new THREE.Line(g,new THREE.LineBasicMaterial({color:0x7fb0cf,transparent:true,opacity:.35})));
    const l=label3(`${LEVEL_JA[lv]} ${z}m`,{fg:'#7fb0cf',border:'#3b5060',h:.15});l.center.set(1.05,.5);l.position.set(0,z,0);root.add(l);}
  // 家具
  for(const fu of layout.furniture){const s=furnSpec(fu),sel=selected===fu,g=new THREE.Group(),col=new THREE.Color(s.c).getHex(),edge=sel?0xffd700:fu.is_human_presence_zone?0x70c9b7:0x0b141c,w=fu.width,d=fu.depth;
    const add=m=>{g.add(edges3(m,edge));return m;};
    if(fu.type==='table'||fu.type==='desk'){add(box3(w,.05,d,mat3(col),w/2,s.h-.025,d/2));const i=Math.min(.06,w/4,d/4);for(const [lx,lz] of [[i,i],[w-i,i],[i,d-i],[w-i,d-i]])g.add(box3(.05,s.h-.05,.05,mat3(0x5a4a3a),lx,(s.h-.05)/2,lz));}
    else if(fu.type==='sofa'){add(box3(w,.42,d,mat3(col),w/2,.21,d/2));const bd=Math.min(.22,d*.3);add(box3(w,s.h-.42,bd,mat3(col),w/2,.42+(s.h-.42)/2,bd/2));}
    else if(fu.type==='bed'){add(box3(w,s.h,d,mat3(col),w/2,s.h/2,d/2));const pd=Math.min(.4,d*.2);add(box3(w*.8,.1,pd,mat3(0xe6edf4),w/2,s.h+.05,.05+pd/2));}
    else if(fu.type==='window')add(box3(w,s.h-s.z0,d,mat3(col,{transparent:true,opacity:.35,depthWrite:false}),w/2,(s.z0+s.h)/2,d/2));
    else add(box3(w,s.h-s.z0,d,mat3(col),w/2,(s.z0+s.h)/2,d/2));
    const l=label3(fu.name,{border:sel?'#ffd700':'#3b5060',h:.14});l.position.set(w/2,s.h+.18,d/2);g.add(l);
    g.userData.item=fu;root.add(g);T.pickables.push(g);T.anchors.push({obj:g,item:fu});}
  // 機器: 足元の影 → 支柱 → 高さマーカー → 本体 → 高さバッジ
  const readings=new Map(sensors().map(s=>[s.device_id,s])),dot=dotTexture();
  for(const d of layout.devices){const s=devSpec(d),sel=selected===d,H=devH(d),[z0,z1]=bodyRange(d),col=new THREE.Color(s.c).getHex(),g=new THREE.Group();
    const shadow=new THREE.Mesh(new THREE.CircleGeometry(.24,32),new THREE.MeshBasicMaterial({color:0x000000,transparent:true,opacity:.42,depthWrite:false}));shadow.rotation.x=-Math.PI/2;shadow.position.y=.008;g.add(shadow);
    const ring=new THREE.Mesh(new THREE.RingGeometry(.22,.26,32),new THREE.MeshBasicMaterial({color:sel?0xffd700:col,transparent:true,opacity:.8,side:THREE.DoubleSide}));ring.rotation.x=-Math.PI/2;ring.position.y=.01;g.add(ring);
    if(H>.01){const pole=new THREE.Mesh(new THREE.CylinderGeometry(.014,.014,H,8),mat3(sel?0xffd700:0xcfe1ee,{emissive:sel?0x403000:0x000000}));pole.position.y=H/2;g.add(pole);}
    const marker=new THREE.Mesh(new THREE.SphereGeometry(.035,16,12),new THREE.MeshBasicMaterial({color:sel?0xffd700:0xffffff}));marker.position.y=H;g.add(marker);
    const body=new THREE.Group();body.position.y=(z0+z1)/2;body.rotation.y=d.type==='sharp_aircon'?Math.PI-(d.blow_direction_deg??90)*Math.PI/180:0;g.add(body);
    let led=null;
    if(d.type==='sharp_aircon'){body.add(edges3(box3(s.w,s.h,s.d,mat3(0xeef4f8),0,0,0),sel?0xffd700:0x17232f));body.add(box3(s.w*.88,.035,.02,mat3(0x203342),0,-s.h*.28,s.d/2+.005));body.add(box3(s.w*.9,.012,.012,mat3(col,{emissive:col,emissiveIntensity:.4}),0,s.h*.2,s.d/2+.004));
      led=new THREE.Mesh(new THREE.SphereGeometry(.014,10,8),new THREE.MeshBasicMaterial({color:0x3a4a56}));led.position.set(s.w*.38,s.h*.05,s.d/2+.01);body.add(led);}
    else if(d.type==='sharp_air_purifier'){body.add(edges3(box3(s.w,s.h,s.d,mat3(col),0,0,0),sel?0xffd700:0x17232f));body.add(box3(s.w*.8,.012,s.d*.7,mat3(0x41525f),0,s.h/2+.006,0));}
    else body.add(edges3(box3(s.w,s.h,s.d,mat3(col),0,0,0),sel?0xffd700:0x17232f));
    const tag=label3(`${s.label} ${fmtH(H)}`,{border:sel?'#ffd700':s.c,h:.17});tag.position.y=z1+.2;g.add(tag);
    const r=readings.get(d.id);if(r){const t=label3(`${fmt(r.temperature)}℃ / ${Math.round(r.humidity)}%`,{border:'#3b5060',h:.15});t.position.y=z1+.4;g.add(t);}
    g.userData.item=d;root.add(g);T.pickables.push(g);T.anchors.push({obj:g,item:d});
    if(d.type==='sharp_aircon'){const N=120,geo=new THREE.BufferGeometry();geo.setAttribute('position',new THREE.BufferAttribute(new Float32Array(N*3),3));geo.setAttribute('color',new THREE.BufferAttribute(new Float32Array(N*3),3));
      const pts=new THREE.Points(geo,new THREE.PointsMaterial({size:.1,map:dot,vertexColors:true,transparent:true,depthWrite:false,blending:THREE.AdditiveBlending}));pts.frustumCulled=false;root.add(pts);T.flows.push({d,pts,geo,N,led});}}
  T.key=key3D();T.layoutRef=layout;
}
function update3DFlows(time){
  for(const fl of T.flows){const unit=unitFor(fl.d.id),on=!!unit?.is_on;if(fl.led)fl.led.material.color.setHex(on?0x5dff9c:0x3a4a56);fl.pts.visible=on&&$('airflow').checked;if(!fl.pts.visible)continue;
    const {base,speed,pitch}=flowParams(fl.d,unit,time),H=devH(fl.d),pos=fl.geo.attributes.position.array,col=fl.geo.attributes.color.array;
    for(let i=0;i<fl.N;i++){const prog=(time/2600*speed+i/fl.N)%1,ang=(base+((i*7)%9-4)*6)*Math.PI/180,dist=.15+prog*2.8,lift=((i*13)%5-2)*.03;
      const z=Math.max(.04,Math.min(WALL_H-.02,H-.1+Math.tan(pitch)*dist-.05*dist*dist+lift)),k=(1-prog)*.95;
      pos.set([fl.d.x+Math.sin(ang)*dist,z,fl.d.y-Math.cos(ang)*dist],i*3);col.set([.6*k,.95*k,.93*k],i*3);}
    fl.geo.attributes.position.needsUpdate=true;fl.geo.attributes.color.needsUpdate=true;}
}
function render3D(time){
  if(!T)return;
  if(T.layoutRef!==layout||T.key!==key3D())build3D();
  if(T.needsCamera)resetCamera();
  for(const {obj,item} of T.anchors)obj.position.set(item.x,0,item.y);
  T.heatMesh.visible=$('heatmap').checked;if(T.heatMesh.visible&&heatDirty){rebuildHeat();T.heatTex.needsUpdate=true;}
  update3DFlows(time);T.controls.update();T.renderer.render(T.scene,T.camera);
}
function ray3D(e){const r=T.renderer.domElement.getBoundingClientRect();T.raycaster.setFromCamera(new THREE.Vector2((e.clientX-r.left)/r.width*2-1,-(e.clientY-r.top)/r.height*2+1),T.camera);return T.raycaster;}
// 機器・家具を部屋より優先して選ぶ
function hit3D(e){const hits=ray3D(e).intersectObjects(T.pickables,true).filter(h=>h.object.isMesh);let room=null;
  for(const h of hits){let o=h.object;while(o&&!o.userData.item)o=o.parent;if(!o)continue;if(!isRoomItem(o.userData.item))return {item:o.userData.item,point:h.point};room??={item:o.userData.item,point:h.point};}return room;}
function down3D(e){if(!layout||e.button!==0||activeTab!=='settings')return;const hit=hit3D(e);T.down={x:e.clientX,y:e.clientY,hit};
  if(hit&&!isRoomItem(hit.item)){T.controls.enabled=false;selectItem(hit.item);T.drag={id:e.pointerId,item:hit.item,plane:new THREE.Plane(new THREE.Vector3(0,1,0),-hit.point.y),dx:hit.point.x-hit.item.x,dz:hit.point.z-hit.item.y,moved:false};T.el.setPointerCapture(e.pointerId);}}
function move3D(e){const g=T?.drag;if(!g||e.pointerId!==g.id)return;const p=ray3D(e).ray.intersectPlane(g.plane,new THREE.Vector3());if(!p)return;const r1=v=>Math.round(v*10)/10,nx=r1(p.x-g.dx),ny=r1(p.z-g.dz);
  if(nx===g.item.x&&ny===g.item.y)return;g.item.x=nx;g.item.y=ny;clampItem(g.item);g.moved=true;markDirty();}
function up3D(e){if(!T)return;if(T.drag){if(T.drag.moved)showSelection();T.drag=null;T.controls.enabled=true;T.down=null;return;}
  const d=T.down;T.down=null;if(!d||Math.hypot(e.clientX-d.x,e.clientY-d.y)>5)return;selectItem(d.hit?.item||null);} // クリック（ドラッグなし）だけ選択を変える
const VIEW_HINTS={'2d':'家具・機器をドラッグして移動。タップすると詳細を編集できます。色はセンサー実測値からの推定です。',
  iso:'2.5D 鳥瞰: 機器は設置高さに浮かせて描き、点線（ドロップライン）と床の影で床面位置を示します。ドラッグで床面上を移動できます。',
  '3d':'3D 空間: ドラッグで回転・ホイールでズーム・右ドラッグで移動。家具・機器はクリックで選択、ドラッグで水平に移動できます。'};
const OPS_HINT='リアルタイム表示（閲覧専用）。色はセンサー実測値からの推定です。配置の編集は「間取り・設定」タブで行えます。';
function updateHint(){$('view-hint').textContent=activeTab==='settings'?VIEW_HINTS[viewMode]:OPS_HINT;}
async function setView(mode){
  if(!VIEW_HINTS[mode])mode='2d';
  if(mode==='3d'){try{await ensureThree();if(!T)init3D();}catch(e){notice('3D 表示用のライブラリ（Three.js）を読み込めませんでした。ネットワーク接続を確認してください',true);return;}}
  viewMode=mode;dragging=null;try{localStorage.setItem('floorView',mode);}catch{}
  for(const b of document.querySelectorAll('.view-switch button')){const on=b.dataset.view===mode;b.classList.toggle('active',on);b.setAttribute('aria-pressed',String(on));}
  canvas.hidden=mode==='3d';$('three-container').hidden=mode!=='3d';$('reset-camera').hidden=mode!=='3d';updateHint();
  if(mode==='3d')size3D();else resize();
}
for(const b of document.querySelectorAll('.view-switch button'))b.addEventListener('click',()=>setView(b.dataset.view));
$('reset-camera').onclick=resetCamera;
new ResizeObserver(resize).observe(canvas);
let activeTab='ops';
function setTab(tab,persist=true){
  if(tab!=='settings')tab='ops';
  activeTab=tab;dragging=null;
  if(tab==='ops'){try{selectItem(null);}catch{}}
  if(persist){try{localStorage.setItem('activeTab',tab);}catch{}}
  $('main-content').className='tab-'+tab;
  for(const b of document.querySelectorAll('.tabs [data-tab]')){const on=b.dataset.tab===tab;b.setAttribute('aria-selected',String(on));b.tabIndex=on?0:-1;}
  updateHint();
  requestAnimationFrame(()=>{if(viewMode==='3d')size3D();else resize();heatDirty=true;});
}
for(const b of document.querySelectorAll('.tabs [data-tab]'))b.addEventListener('click',()=>setTab(b.dataset.tab));
{let t='ops';try{t=localStorage.getItem('activeTab')||'ops';}catch{}setTab(t,false);}
window.addEventListener('beforeunload',e=>{if(dirty){e.preventDefault();e.returnValue='';}});
function feedbackRoomPicker(){const select=$('feedback-room'),value=select.value;select.replaceChildren(new Option('すべての部屋',''));const zones=new Set((layout.devices||[]).map(d=>d.zone).filter(Boolean));for(const zone of zones){const room=(layout.rooms||[]).find(r=>r.zone===zone);select.add(new Option(room?.name||({living:'リビング',bedroom:'寝室'}[zone])||zone,zone));}for(const d of layout.devices.filter(d=>d.type==='sharp_aircon'))select.add(new Option(d.name||d.id,d.id));select.value=value;}
async function start(){try{layout=await api('/api/layout');loadHousehold();loadLocation();feedbackRoomPicker();$('room-title').textContent=layout.room.name;$('room-width').value=floorOf().width_meters;$('room-depth').value=floorOf().depth_meters;document.querySelector('.section-heading .pill').textContent=`${floorOf().grid_size} m グリッド`;resize();if(layout.devices.some(d=>d.ha_entities?.climate))airconPicker();await poll();}catch(e){notice(e.message,true);}finally{setTimeout(pollLoop,3000);}}
async function pollLoop(){await poll();setTimeout(pollLoop,3000);}

// ================= 判断の記録（提案 → レビュー → 操作。docs/ai_decision_spec.md 5.6） =================
const REVIEW_LABELS={ok:'レビュー済み',skipped:'レビューなし',failed:'レビュー失敗',limit:'上限で停止',limit_month:'月の上限で停止',no_key:'キー未設定',stale_state:'手動操作を優先'};
const VERDICT_LABELS={approve:'承認',modify:'修正',reject:'見送り'};
const OUTCOME_LABELS={partial:'一部失敗',unknown:'到達不明',unconfirmed:'反映未確認',interrupted:'途中中断',failed:'操作失敗',error:'エラー'};
function deviceName(id){return (layout?.devices||[]).find(d=>d.id===id)?.name||id||'エアコン';}
function commandText(c){if(!c)return '';const v=k=>c[k]!=null&&c[k]!=='keep'?c[k]:null,parts=[];if(v('power')==='on')parts.push('電源ON');if(v('power')==='off')parts.push('電源OFF');if(v('mode'))parts.push({cool:'冷房',heat:'暖房',dry:'除湿',fan:'送風',auto:'自動'}[c.mode]||c.mode);if(v('target_temperature')!=null)parts.push(`${c.target_temperature}℃`);if(v('air_volume'))parts.push(`風量${c.air_volume}`);if(v('air_direction'))parts.push(`風向${c.air_direction}`);if(v('plasmacluster'))parts.push(`プラズマクラスター${c.plasmacluster==='on'?'ON':'OFF'}`);if(v('air_purifier_airflow'))parts.push(`清浄機の風量${c.air_purifier_airflow}`);if(v('purifier_humidification'))parts.push(`加湿${c.purifier_humidification==='on'?'ON':'OFF'}`);if(v('purifier_mode'))parts.push(`清浄機${c.purifier_mode}`);return parts.join('・');}
function decisionActionText(r){const cmd=commandText(r.commands),label=OUTCOME_LABELS[r.outcome];if(label)return cmd?`${label}: ${cmd}`:label;return r.written?`操作: ${cmd||'実行'}`:'操作なし';}
function decisionItem(r){
  const li=document.createElement('li'),head=document.createElement('div'),flow=document.createElement('div'),msg=document.createElement('p');
  const time=r.ts?new Date(r.ts).toLocaleString('ja-JP',{month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit'}):'';
  head.className='decision-head';head.textContent=`${time} ${deviceName(r.device)}`;
  const steps=[];
  if(r.proposal){const p=r.proposal;steps.push(`提案: ${p.should_change&&commandText(p.commands)||'変更なし'}${p.uncertain||p.triggers?.length?'（迷い）':''}`);}
  if(r.review){const v=r.review;steps.push(`${REVIEW_LABELS[v.status]||v.status}${v.verdict?`: ${VERDICT_LABELS[v.verdict]||v.verdict}`:''}`);}
  steps.push(decisionActionText(r));
  flow.className='decision-flow';flow.textContent=steps.join(' → ');
  msg.className='muted';msg.textContent=r.message_ja||(r.error?'機器の操作に失敗しました':r.reasoning||'');
  li.classList.toggle('written',r.outcome?r.outcome==='written':!!r.written);
  li.classList.toggle('outcome-issue',Boolean(OUTCOME_LABELS[r.outcome]));
  li.append(head,flow,msg);return li;
}
// A calm room that needs nothing is not "idle": count only cycles that wanted a change (or hesitated) and did not write.
function wanted(r){return !!r.proposal&&(r.proposal.should_change||r.proposal.uncertain||(r.proposal.triggers||[]).length>0);}
function idleStreaks(records){const streak={},done=new Set();for(const r of records){if(done.has(r.device)||r.dry_run)continue;if(r.written||!wanted(r)){done.add(r.device);continue;}streak[r.device]=(streak[r.device]||0)+1;}return streak;}
async function pollDecisions(){
  try{const data=await api('/api/decisions?limit=30');const v=data.review||{};
    $('review-state').textContent=!v.enabled?'自動運転は一次判断をそのまま適用しています':!v.configured?'レビュー用のキーが未設定のため、自動運転では操作しません':`レビュー: ${v.model} ・ 今日の残り ${v.remaining_today}/${v.max_per_day} 回 ・ 今月の残り ${v.month_left_jpy}/${v.monthly_limit_jpy} 円`;
    const long=Object.entries(idleStreaks(data.records)).filter(([,n])=>n>=3);
    $('decision-alert').hidden=!(v.enabled&&long.length);$('decision-alert').textContent=long.map(([d,n])=>`${deviceName(d)}は${n}周続けて操作していません`).join('、')+(long.length?'。今すぐ変えたいときは「今すぐAI診断実行（Tune）」を使ってください':'');
    $('decision-list').replaceChildren(...data.records.slice(0,8).map(decisionItem));
    if(!data.records.length)$('decision-list').replaceChildren(Object.assign(document.createElement('li'),{className:'muted',textContent:'まだ記録がありません'}));
  }catch(e){$('review-state').textContent='判断の記録を読めませんでした';}
}
async function decisionLoop(){await pollDecisions();setTimeout(decisionLoop,30000);}
requestAnimationFrame(render);start();decisionLoop();
{let saved='2d';try{saved=localStorage.getItem('floorView')||'2d';}catch{}if(saved!=='2d')setView(saved);}
