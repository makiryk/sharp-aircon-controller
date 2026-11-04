/* Canvas coordinates are metres; sensor IDW uses p=2 and exact-point sampling. */
'use strict';
const $ = id => document.getElementById(id);
const canvas = $('floor-map'), ctx = canvas.getContext('2d');
let layout, snapshot, selected, dragging, viewport, dirty = false, heatDirty = true;
const heat = document.createElement('canvas'), heatCtx = heat.getContext('2d');
let noticeTimer;
const modes = {cool:'冷房',heat:'暖房',dry:'除湿',fan:'送風',auto:'自動',horizontal:'水平',lower:'下向き',upper:'上向き',silent:'静音',low:'弱',med:'中',high:'強'};
const fmt = n => Number.isFinite(n) ? n.toFixed(1) : '—';
function notice(message, error=false) {
  $('notice').textContent=message; $('notice').classList.toggle('error',error); $('notice').style.display='block';
  clearTimeout(noticeTimer); noticeTimer=setTimeout(()=>$('notice').style.display='none',6000);
}
async function api(path, body) {
  const response = await fetch(path, body === undefined ? {} : {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  if (!response.ok) { const data=await response.json().catch(()=>({})); throw new Error(typeof data.detail==='string'?data.detail:`処理に失敗しました (${response.status})`); }
  return response.json();
}
async function busy(button, action) {button.disabled=true;try {await action();}catch(e){notice(e.message,true);}finally{button.disabled=false;}}
function resize() {
  const box=canvas.getBoundingClientRect(), dpr=window.devicePixelRatio||1;
  canvas.width=Math.round(box.width*dpr); canvas.height=Math.round(box.height*dpr);
  ctx.setTransform(dpr,0,0,dpr,0,0);
  if(!layout)return;
  const f=floorOf(),scale=Math.min((box.width-64)/f.width_meters,(box.height-64)/f.depth_meters);
  viewport={scale,floor:f,x:(box.width-f.width_meters*scale)/2,y:(box.height-f.depth_meters*scale)/2,w:box.width,h:box.height};
  heatDirty=true;
}
const floorOf=()=>layout.floor||layout.room;
const roomsOf=()=>layout.rooms?.length?layout.rooms:[{id:'room_1',name:layout.room.name,x:0,y:0,width:layout.room.width_meters,depth:layout.room.depth_meters,zone:''}];
function point(x,y){return [viewport.x+x*viewport.scale,viewport.y+y*viewport.scale];}
function sensors() {
  return (snapshot?.sensors||[]).map(s=>{const d=layout.devices.find(d=>d.id===s.device_id);return {...s,x:d?.x??s.x,y:d?.y??s.y,zone:d?.zone??s.zone};}).filter(s=>[s.x,s.y,s.temperature].every(Number.isFinite));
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
  requestAnimationFrame(render);if(!viewport||!layout)return;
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
  ctx.lineCap='round';ctx.strokeStyle='#506e87';for(const wall of layout.walls||[]){const [ax,ay]=point(wall.x1,wall.y1),[bx,by]=point(wall.x2,wall.y2);ctx.lineWidth=Math.max(4,Math.min(6,(wall.thickness||.1)*v.scale));ctx.beginPath();ctx.moveTo(ax,ay);ctx.lineTo(bx,by);ctx.stroke();}ctx.lineCap='butt';
  for(const f of layout.furniture){const [x,y]=point(f.x,f.y),fw=f.width*v.scale,fh=f.depth*v.scale;ctx.fillStyle=f.type==='window'?'#8dd9ee99':'#283b4be0';ctx.strokeStyle=selected===f?'#ffd700':f.is_human_presence_zone?'#70c9b7':'#7f95a7';ctx.lineWidth=selected===f?3:1;ctx.beginPath();ctx.roundRect(x,y,fw,fh,Math.min(9,fw/3,fh/3));ctx.fill();ctx.stroke();if(selected===f){ctx.strokeStyle='#17232f';ctx.lineWidth=1;ctx.beginPath();ctx.roundRect(x-3,y-3,fw+6,fh+6,Math.min(11,fw/3+3,fh/3+3));ctx.stroke();}if(f.type==='sofa'){ctx.strokeRect(x+5,y+5,Math.max(1,fw-10),Math.max(1,fh/3));}text(f.name,x+7,y+Math.min(fh-5,fh/2+5));}
  if(snapshot&&$('airflow').checked){
    const offsets={horizontal:0,upper:-18,lower:28,auto:Math.sin(time/1800)*20};
    for(const d of layout.devices.filter(d=>d.type==='sharp_aircon')){const unit=unitFor(d.id);if(!unit?.is_on)continue;const base=(d.blow_direction_deg??90)+(offsets[unit.air_direction??'auto']??0),speed={silent:.35,low:.5,med:.8,high:1.2,auto:.7}[unit.air_volume]??.7;
      for(let i=0;i<36;i++){const progress=((time/2600*speed+i/36)%1),angle=(base+(i%5-2)*9)*Math.PI/180,distance=progress*2.6;const [x,y]=point(d.x+Math.sin(angle)*distance,d.y-Math.cos(angle)*distance);ctx.strokeStyle=`rgba(152,242,236,${(1-progress)*.7})`;ctx.lineWidth=2;ctx.beginPath();ctx.moveTo(x,y);ctx.lineTo(x-Math.sin(angle)*10,y+Math.cos(angle)*10);ctx.stroke();}
    }
  }
  for(const d of layout.devices){const [x,y]=point(d.x,d.y);ctx.fillStyle=d.type==='sharp_aircon'?'#8ee5dc':d.type==='sharp_air_purifier'?'#d4dce7':'#ffda8c';ctx.strokeStyle=selected===d?'#ffd700':'#17232f';ctx.lineWidth=3;ctx.beginPath();ctx.roundRect(x-12,y-12,24,24,6);ctx.fill();ctx.stroke();if(selected===d){ctx.strokeStyle='#ffd700';ctx.lineWidth=2;ctx.beginPath();ctx.roundRect(x-17,y-17,34,34,10);ctx.stroke();ctx.strokeStyle='#17232f';ctx.lineWidth=1;ctx.beginPath();ctx.roundRect(x-19,y-19,38,38,12);ctx.stroke();}text(d.type==='sharp_aircon'?'AC':d.type==='sharp_air_purifier'?'AP':'S',x-8,y+4,'#13242e',10);}
  // Badges remain inside the room, including for devices at the wall.
  for(const s of sensors()){const [x,y]=point(s.x,s.y),bx=Math.min(Math.max(x+17,v.x+3),v.x+w-106),by=Math.min(Math.max(y-27,v.y+3),v.y+h-28);ctx.fillStyle='#101c2aee';ctx.beginPath();ctx.roundRect(bx,by,103,25,6);ctx.fill();text(`${fmt(s.temperature)}℃ / ${Math.round(s.humidity)}%`,bx+6,by+17);}
  ctx.restore();ctx.strokeStyle='#7a95a6';ctx.lineWidth=2;ctx.strokeRect(v.x,v.y,w,h);text('0 m',v.x,v.y-12,'#91a6b9');text(`${r.width_meters} m`,v.x+w-30,v.y-12,'#91a6b9');text(`${r.depth_meters} m`,v.x+4,v.y+h+20,'#91a6b9');
}
function locationOf(event){const rect=canvas.getBoundingClientRect();return {x:(event.clientX-rect.left-viewport.x)/viewport.scale,y:(event.clientY-rect.top-viewport.y)/viewport.scale};}
function markDirty(){dirty=true;heatDirty=true;$('save').textContent='レイアウト保存 • 未保存';}
function clampItem(item){const f=floorOf();item.x=Math.max(0,Math.min(f.width_meters-(item.width?Math.min(item.width,f.width_meters):0),item.x));item.y=Math.max(0,Math.min(f.depth_meters-(item.depth?Math.min(item.depth,f.depth_meters):0),item.y));}
const HANDLE_PX=20,MIN_ROOM=1;
function roomCorners(r){return {nw:[r.x,r.y],ne:[r.x+r.width,r.y],sw:[r.x,r.y+r.depth],se:[r.x+r.width,r.y+r.depth]};}
function handleAt(p){if(!isRoomItem(selected))return null;const rad=HANDLE_PX/viewport.scale;for(const [k,[cx,cy]] of Object.entries(roomCorners(selected)))if(Math.abs(p.x-cx)<=rad&&Math.abs(p.y-cy)<=rad)return k;return null;}
const inRoom=(r,x,y,w=0,d=0)=>x>=r.x-1e-9&&y>=r.y-1e-9&&x+w<=r.x+r.width+1e-9&&y+d<=r.y+r.depth+1e-9;
canvas.addEventListener('pointerdown',e=>{
  if(!viewport||!layout)return;const p=locationOf(e),radius=18/viewport.scale;
  const corner=handleAt(p);
  if(corner){const r=selected;dragging={id:e.pointerId,item:r,mode:'resize',corner,right:r.x+r.width,bottom:r.y+r.depth};canvas.setPointerCapture(e.pointerId);return;}
  const item=[...layout.devices].reverse().find(d=>Math.hypot(d.x-p.x,d.y-p.y)<radius)||[...layout.furniture].reverse().find(f=>p.x>=f.x&&p.x<=f.x+f.width&&p.y>=f.y&&p.y<=f.y+f.depth);
  const hit=item||[...(layout.rooms||[])].reverse().find(r=>p.x>=r.x&&p.x<=r.x+r.width&&p.y>=r.y&&p.y<=r.y+r.depth);
  if(!hit){selected=null;$('selection').hidden=true;return;}selected=hit;if(hit.type==='sharp_aircon')syncAirconSelect(hit);dragging={id:e.pointerId,dx:p.x-hit.x,dy:p.y-hit.y,item:hit,mode:'move'};
  if(isRoomItem(hit)){dragging.sx=hit.x;dragging.sy=hit.y;dragging.children=[...layout.devices.filter(d=>inRoom(hit,d.x,d.y)),...layout.furniture.filter(f=>inRoom(hit,f.x,f.y,f.width,f.depth))].map(c=>({c,x:c.x,y:c.y}));}
  canvas.setPointerCapture(e.pointerId);showSelection();
});
canvas.addEventListener('pointermove',e=>{
  if(!viewport||!layout)return;const p=locationOf(e);
  if(!dragging){const c=handleAt(p);canvas.style.cursor=c?(c==='nw'||c==='se'?'nwse-resize':'nesw-resize'):(isRoomItem(selected)&&inRoom(selected,p.x,p.y)?'move':'');return;}
  if(e.pointerId!==dragging.id)return;const d=dragging.item,f=floorOf(),r1=v=>Math.round(v*10)/10;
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
function showSelection(){if(!selected)return;$('selection').hidden=false;$('selected-title').textContent=selected.name;$('item-name').value=selected.name;$('item-x').value=selected.x;$('item-y').value=selected.y;const isRoom=isRoomItem(selected),furniture='width'in selected;$('furniture-fields').hidden=!furniture;$('furniture-flags').hidden=isRoom;$('room-fields').hidden=!isRoom;$('device-fields').hidden=furniture;
  if(isRoom){$('item-width').value=selected.width;$('item-depth').value=selected.depth;$('item-zone').value=selected.zone||'';}
  else if(furniture){$('item-width').value=selected.width;$('item-depth').value=selected.depth;$('human-zone').checked=selected.is_human_presence_zone;$('solar-zone').checked=selected.has_solar_radiation;}
  else{$('item-height').value=selected.height_level;$('item-angle').value=selected.blow_direction_deg??90;$('primary-human').checked=selected.is_primary_human_point;$('device-zone').value=selected.zone||'';}
}
$('apply-item').onclick=()=>{if(!selected)return;const x=Number($('item-x').value),y=Number($('item-y').value),width=Number($('item-width').value),depth=Number($('item-depth').value);if(!Number.isFinite(x)||!Number.isFinite(y)||('width'in selected&&(!(width>0)||!(depth>0))))return notice('有効な座標・サイズを入力してください',true);Object.assign(selected,{name:$('item-name').value,x,y});if(isRoomItem(selected)){const oldZone=selected.zone||'',zone=$('item-zone').value.trim();Object.assign(selected,{width,depth,zone});if(zone!==oldZone)layout.devices.forEach(d=>{if(selected.x<=d.x&&d.x<selected.x+selected.width&&selected.y<=d.y&&d.y<selected.y+selected.depth)d.zone=zone;});}else if('width'in selected)Object.assign(selected,{width,depth,is_human_presence_zone:$('human-zone').checked,has_solar_radiation:$('solar-zone').checked});else{const level=$('item-height').value;Object.assign(selected,{height_level:level,height_meters:{floor:.2,seating:.8,standing:1.5,ceiling:2.3}[level],blow_direction_deg:Number($('item-angle').value),is_primary_human_point:$('primary-human').checked,zone:$('device-zone').value.trim()});}clampItem(selected);markDirty();showSelection();};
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
$('delete-furniture').onclick=()=>{const i=layout.furniture.indexOf(selected);if(i<0)return;layout.furniture.splice(i,1);selected=null;$('selection').hidden=true;markDirty();notice('家具を削除しました');};
document.addEventListener('keydown',e=>{
  if(e.key==='Escape'){selected=null;$('selection').hidden=true;return;}
  if((e.key==='Delete'||e.key==='Backspace')&&selected&&!['INPUT','TEXTAREA','SELECT'].includes(e.target.tagName)){
    if(layout.furniture.includes(selected)){e.preventDefault();$('delete-furniture').click();}
    else if(isRoomItem(selected)){e.preventDefault();$('delete-room').click();}
  }
});
$('selection').addEventListener('keydown',e=>{if(e.key==='Enter'&&e.target.tagName==='INPUT'&&e.target.type!=='checkbox'){e.preventDefault();$('apply-item').click();}});
$('save').onclick=()=>busy($('save'),async()=>{const data=await api('/api/layout',layout);layout=data;selected=null;$('selection').hidden=true;dirty=false;$('save').textContent='レイアウト保存';$('room-title').textContent=layout.room.name;heatDirty=true;notice('レイアウトを保存しました');await poll();});
// 複数台のエアコン: snapshot.aircons を選択肢にし、表示と手動操作の対象を切り替える
const aircons=()=>snapshot?.aircons?.length?snapshot.aircons:(snapshot?.aircon?[snapshot.aircon]:[]);
// 構成台数（レイアウト）で複数台かを判断する。応答した台数で判断すると、1台が欠けたときに取り違える
const configuredAircons=()=>(layout?.devices||[]).filter(d=>d.type==='sharp_aircon').length;
// 状態は ID の一致だけで引く（欠測の機器に別の機器の状態を当てない）。ID の無い旧形式の単一台だけ例外
const unitFor=id=>aircons().find(a=>a.device_id===id)||(configuredAircons()<=1&&aircons().length===1&&!aircons()[0].device_id?aircons()[0]:null);
function airconPicker(){let sel=$('aircon-select');if(!sel){sel=document.createElement('select');sel.id='aircon-select';sel.setAttribute('aria-label','対象のエアコン');sel.onchange=()=>{const d=(layout?.devices||[]).find(d=>d.type==='sharp_aircon'&&(d.device_id||d.id)===sel.value);if(d){selected=d;showSelection();}lastStatus&&updateStatus(lastStatus);};$('aircon-state').before(sel);}
  const units=aircons(),keep=sel.value,ids=units.map(a=>a.device_id??'').join('|');if(sel.dataset.ids!==ids){sel.replaceChildren(...units.map(a=>{const o=document.createElement('option');o.value=a.device_id??'';o.textContent=(a.name||a.device_id||a.ip_address||'エアコン')+(a.stale?' (未接続)':'');return o;}));sel.dataset.ids=ids;if(units.some(a=>(a.device_id??'')===keep))sel.value=keep;}
  sel.hidden=configuredAircons()<2;return units.find(a=>(a.device_id??'')===sel.value)||units[0];}
let lastStatus=null,lastSynced='';
function syncAirconSelect(d){const sel=$('aircon-select');if(!sel)return;const id=d.device_id||d.id;if([...sel.options].some(o=>o.value===id)&&sel.value!==id){sel.value=id;lastStatus&&updateStatus(lastStatus);}}
// 手動操作フォームを対象エアコンの現在値に合わせる（変化があったときだけ。入力途中の値を3秒ごとに潰さない）
function syncControlForm(unit,id){if(!unit)return;const vals={power:unit.is_on?'on':'off',mode:unit.operation_mode,target_temperature:unit.target_temperature||26,air_volume:unit.air_volume||'auto',air_direction:unit.air_direction||'auto'};const key=id+'|'+JSON.stringify(vals);if(key===lastSynced)return;lastSynced=key;const form=$('control-form');for(const [name,v]of Object.entries(vals)){const el=form.elements[name];if(!el||v==null)continue;if(el.tagName==='SELECT'&&![...el.options].some(o=>o.value===String(v)))continue;el.value=v;}}
function updateStatus(data){lastStatus=data;snapshot=data.snapshot;heatDirty=true;const s=snapshot,a=airconPicker();syncControlForm(a,$('aircon-select')?.value||'');$('human-temp').textContent=fmt(s.human_zone_temp);$('human-humidity').textContent=`/ ${fmt(s.human_zone_humidity)}%`;$('stratification').textContent=`${fmt(s.vertical_temp_diff)}℃`;$('di').textContent=fmt(s.human_zone_di);$('power').textContent=a.stale?'OFF (未接続)':(a.is_on?'ON':'OFF');
  const dl=$('aircon-state');dl.replaceChildren();for(const [label,value]of [['状態',a.stale?'未接続 (オフライン)':'通信正常'],['モード',modes[a.operation_mode]||a.operation_mode],['設定温度',a.target_temperature!=null?`${fmt(a.target_temperature)}℃`:'--'],['風量',modes[a.air_volume]||a.air_volume],['風向',modes[a.air_direction]||a.air_direction],['吸込温度',`${fmt(a.internal_temperature)}℃`]]){const dt=document.createElement('dt'),dd=document.createElement('dd');dt.textContent=label;dd.textContent=value;dl.append(dt,dd);}
  // 複数台では選択中の機器の判断だけを出す（他の機器の判断を取り違えない）。単一台は従来どおり。
  const multi=configuredAircons()>1,dec=multi?data.decisions?.[a?.device_id]:(data.decision||(a&&data.decisions?.[a.device_id]));
  if(dec){$('ai-message').textContent=dec.user_message_ja;$('ai-reasoning').textContent=dec.reasoning;}
  else if(multi){$('ai-message').textContent='このエアコンはまだ評価されていません';$('ai-reasoning').textContent='';}
  $('sensor-list').replaceChildren();for(const sensor of s.sensors){const div=document.createElement('div'),name=document.createElement('strong'),value=document.createElement('span');div.className='sensor';name.textContent=sensor.name;value.textContent=`${fmt(sensor.temperature)}℃ · ${fmt(sensor.humidity)}% · DI ${fmt(sensor.heat_index)}`;div.append(name,value);$('sensor-list').append(div);}$('updated').textContent=`測定 ${new Date(s.timestamp).toLocaleTimeString('ja-JP')}`;
}
async function poll(){try{const data=await api('/api/status');updateStatus(data);$('connection').textContent='● リアルタイム監視中';}catch(e){$('connection').textContent='接続エラー • 再試行中';$('updated').textContent='表示値は最終取得時点の値です';}}
$('tune').onclick=()=>busy($('tune'),async()=>{const result=await api('/api/ai/tune',{});notice(result.executed?'AI診断と制御を実行しました':'AI診断完了：設定を維持します');await poll();});
$('control-form').onsubmit=e=>{e.preventDefault();busy(e.submitter,async()=>{const values=Object.fromEntries(new FormData(e.target));values.target_temperature=Number(values.target_temperature);const id=$('aircon-select')?.value;await api('/api/aircon/control'+(id?`?device_id=${encodeURIComponent(id)}`:''),values);notice('設定を反映しました');await poll();});};
new ResizeObserver(resize).observe(canvas);
window.addEventListener('beforeunload',e=>{if(dirty){e.preventDefault();e.returnValue='';}});
async function start(){try{layout=await api('/api/layout');$('room-title').textContent=layout.room.name;$('room-width').value=floorOf().width_meters;$('room-depth').value=floorOf().depth_meters;document.querySelector('.section-heading .pill').textContent=`${floorOf().grid_size} m グリッド`;resize();await poll();}catch(e){notice(e.message,true);}finally{setTimeout(pollLoop,3000);}}
async function pollLoop(){await poll();setTimeout(pollLoop,3000);}
requestAnimationFrame(render);start();
