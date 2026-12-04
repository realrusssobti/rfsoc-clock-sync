'use strict';
const $=id=>document.getElementById(id),NS='http://www.w3.org/2000/svg';let state=null,pending=false,lastError='';let pollRequest=0,pollCommitted=0;
function svg(tag,attrs,text){const n=document.createElementNS(NS,tag);for(const[k,v]of Object.entries(attrs))n.setAttribute(k,v);if(text!==undefined)n.textContent=text;return n;}
const fmt=(n,d=1)=>Number.isFinite(n)?n.toFixed(d):'—';
const percent=n=>Number.isFinite(n)?fmt(n*100,0)+'%':'—';
const fresh=s=>s.running&&s.updated_at&&Date.now()/1000-s.updated_at<2;
const support=c=>Number.isFinite(c.relative_likelihood)?Math.max(0,Math.min(1,c.relative_likelihood)):1;
// A clean form follows changes made through another tab or the local API.
// Preserve edits until their own successful save; polling must not replace typing.
const settingFields=[['spacing','spacing_m',1],['frequency','frequency_hz',1e6],['bandwidth','bandwidth_hz',1],['known-bearing','known_bearing_deg',1],['known-range','known_range_m',1],['cal-life','calibration_lifetime_s',1],['phase-sign','phase_sign',1],['sim-bearing','simulation_bearing_deg',1]];
const dirtySettings=new Set(),settingEdits=new Map();
for(const[id,key]of settingFields){const edited=()=>{dirtySettings.add(key);settingEdits.set(key,(settingEdits.get(key)||0)+1);};$(id).addEventListener('input',edited);$(id).addEventListener('change',edited);}
function syncSettings(settings){for(const[id,key,div]of settingFields){const field=$(id);if(!dirtySettings.has(key)&&document.activeElement!==field){field.value=settings[key]/div;if(id==='sim-bearing')$('sim-value').textContent=field.value+'°';}}}
function acknowledgeSettings(body,edits){for(const[id,key,div]of settingFields){if(Object.hasOwn(body,key)&&(settingEdits.get(key)||0)===(edits.get(key)||0)&&$(id).value!==''&&Number($(id).value)*div===body[key])dirtySettings.delete(key);}}
function config(){return {spacing_m:Number($('spacing').value),frequency_hz:Number($('frequency').value)*1e6,bandwidth_hz:Number($('bandwidth').value),known_bearing_deg:Number($('known-bearing').value),known_range_m:Number($('known-range').value),calibration_lifetime_s:Number($('cal-life').value),phase_sign:Number($('phase-sign').value),simulation_bearing_deg:Number($('sim-bearing').value)};}
async function command(path,body={}){if(pending)return;const edits=new Map(settingEdits);pending=true;lastError='';try{const r=await fetch('/api/'+path,{method:'POST',headers:{'Content-Type':'application/json','X-Emitter-Map':'1'},body:JSON.stringify(body)});const data=await r.json();if(!r.ok)throw Error(data.error||'Request failed');if(path==='config')acknowledgeSettings(body,edits);await poll();return data;}catch(e){lastError=e.message;$('notice').textContent=e.message;$('notice').className='notice error';}finally{pending=false;if(state)pilotControls(state);}}
$('setup').addEventListener('submit',e=>{e.preventDefault();command('config',config());});
$('start').onclick=async()=>{const saved=await command('config',config());if(saved)await command('start',{source:$('source').value});};
$('stop').onclick=()=>command('stop');
$('pilot-start').onclick=async()=>{const saved=await command('config',config());if(saved)await command('pilot/start');};
$('pilot-stop').onclick=()=>command('pilot/stop');
$('source').onchange=()=>{if(state)pilotControls(state);};
$('frequency').oninput=()=>{if(state)pilotControls(state);};
function pilotControls(s){const tx=s.pilot_tx||{},sim=$('source').value==='simulation',ready=s.receivers?.state==='streaming';
 $('pilot-start').disabled=pending||!s.running||s.busy||sim||!s.pluto_available||tx.running||!ready;
 $('pilot-start').textContent=tx.running?'Pilot transmitting':'Start looped pilot';
 $('pilot-stop').disabled=pending||!tx.running;
 $('frequency').disabled=s.running||tx.running;
 const frequency=tx.running?tx.frequency_hz/1e6:Number($('frequency').value);
 $('pilot-tx-status').textContent=tx.error?tx.error:tx.running?'Transmitting at '+fmt(frequency,3)+' MHz':sim?'Available with live RFSoC receivers.':!s.pluto_available?'Pluto unavailable.':!s.running?'Start live listening to enable · '+fmt(frequency,3)+' MHz':'Pilot stopped · '+fmt(frequency,3)+' MHz';
 $('pilot-tx-status').className='help'+(tx.error?' error-text':tx.running?' active-text':'');
}

$('calibrate').onclick=async()=>{const saved=await command('config',config());if(saved)await command('calibrate',{use_pluto:$('pluto').checked});};
$('sim-bearing').oninput=()=>{$('sim-value').textContent=$('sim-bearing').value+'°';};
$('sim-bearing').onchange=()=>command('config',{simulation_bearing_deg:Number($('sim-bearing').value)});
$('front-only').onchange=()=>{if(state)drawMap(state);};
function drawGrid(spacing){const map=$('map'),compact=map.clientWidth<600,viewWidth=compact?600:800,viewHeight=compact?590:580;map.setAttribute('viewBox',compact?'100 -10 600 590':'0 0 800 580');const scale=Math.min(map.clientWidth/viewWidth,map.clientHeight/viewHeight);map.style.setProperty('--map-label-size',12/Math.max(scale,.1)+'px');const g=$('map-grid'),labels=$('map-labels');g.replaceChildren();labels.replaceChildren();const cx=400,cy=286,R=230;
 for(const r of [76,153,230])g.append(svg('circle',{cx,cy,r,fill:'none',stroke:'#34434c','stroke-width':1}));
 for(let a=-180;a<180;a+=15){const t=a*Math.PI/180,x=cx+R*Math.sin(t),y=cy-R*Math.cos(t);g.append(svg('line',{x1:cx+(R-6)*Math.sin(t),y1:cy-(R-6)*Math.cos(t),x2:x,y2:y,stroke:'#738a96'}));if(a%30===0)labels.append(svg('text',{x:cx+(R+22)*Math.sin(t),y:cy-(R+22)*Math.cos(t)+4,'text-anchor':'middle'},a+'°'));}
 g.append(svg('line',{x1:cx-R,y1:cy,x2:cx+R,y2:cy,stroke:'#34434c','stroke-dasharray':'4 6'}));g.append(svg('line',{x1:cx,y1:cy-R,x2:cx,y2:cy+R,stroke:'#34434c','stroke-dasharray':'4 6'}));
 g.append(svg('line',{x1:332,y1:cy,x2:468,y2:cy,stroke:'#d5e4e8','stroke-width':2}));for(const[x,label]of [[332,'L'],[468,'R']]){g.append(svg('circle',{cx:x,cy,r:6,fill:'#d5e4e8'}));labels.append(svg('text',{x,y:cy+23,'text-anchor':'middle'},label));}labels.append(svg('text',{x:400,y:cy+(compact?55:45),'text-anchor':'middle'},fmt(spacing,2)+' m baseline'));labels.append(svg('text',{x:400,y:compact?10:21,'text-anchor':'middle'},'FORWARD BROADSIDE'));}
function drawMap(s){drawGrid(s.settings.spacing_m);const g=$('map-rays');g.replaceChildren();const bearing=s.bearing,detected=s.measurement?.pilot_detected===true,candidates=fresh(s)&&detected&&bearing?.valid?bearing.candidates:[];
 const shown=candidates.filter(c=>Number.isFinite(c.bearing_deg)&&(!$('front-only').checked||Math.abs(c.bearing_deg)<=90)).sort((a,b)=>support(b)-support(a));
 for(const c of [...shown].reverse()){const value=support(c);if(value<=0)continue;const t=c.bearing_deg*Math.PI/180,rear=Math.abs(c.bearing_deg)>90,radius=225*value,color=rear?'#ffc66d':'#64dbc0',opacity=.2+.8*value;
  g.append(svg('line',{x1:400,y1:286,x2:400+radius*Math.sin(t),y2:286-radius*Math.cos(t),stroke:color,'stroke-width':.8+2.2*value,'stroke-opacity':opacity,'stroke-dasharray':rear?'5 5':'none','vector-effect':'non-scaling-stroke'}));
  g.append(svg('circle',{cx:400+radius*Math.sin(t),cy:286-radius*Math.cos(t),r:2+2*value,fill:color,opacity}));
 }
 const empty=$('map-empty');empty.hidden=shown.length>0;
 empty.querySelector('strong').textContent=!s.running?'Receiver idle':!fresh(s)?'Samples not current':!detected?'Known pilot not detected':s.busy?'Calibrating pilot':'No calibrated bearing';
 empty.querySelector('span').textContent=!s.running?'Start live listening and the known pilot.':!fresh(s)?'Waiting for fresh samples from both receivers.':!detected?'Bearing estimates clear until both receivers match the known waveform.':'Calibrate the pilot at its known position to display bearings.';
 $('branches').textContent=shown.length?shown.length+' direction hypotheses'+($('front-only').checked?' · front assumption':' · aliases retained'):'No calibrated directions';
 const note=bearing?.likelihood_note||bearing?.likelihood_reason||'',unresolved=bearing?.aliases_resolvable===false?'Aliases unresolved; tied scores do not identify a unique direction.':'';
 $('likelihood-note').textContent=[note,unresolved,'Scores are % of peak likelihood, not confidence.'].filter(Boolean).join(' ');
 const list=$('candidates');list.replaceChildren();if(!shown.length)list.textContent=!detected&&fresh(s)?'No known-pilot match; no bearing estimates.':bearing?.reason||'No calibrated observations yet.';
 for(const c of shown){const n=document.createElement('span'),angle=document.createElement('strong'),score=document.createElement('small');n.className='candidate'+(Math.abs(c.bearing_deg)>90?' rear':'');angle.textContent=fmt(c.bearing_deg,1)+'°'+(Math.abs(c.bearing_deg)>90?' rear':'');score.textContent=fmt(support(c)*100,support(c)<.1?1:0)+'% of peak';n.append(angle,score);list.append(n);}
}
function spectrum(m){const g=$('spectrum'),width=Math.min(800,g.clientWidth),left=44,right=width-24,top=20,bottom=145;g.setAttribute('viewBox',`0 0 ${width} 180`);g.replaceChildren();if(!m?.spectrum){g.append(svg('text',{x:width/2,y:90,'text-anchor':'middle'},'Waiting for receiver samples'));return;}const d=m.spectrum,f=d.frequency_hz,all=[...d.left_db,...d.right_db];const low=Math.floor(Math.min(...all)/10)*10,high=Math.ceil(Math.max(...all)/10)*10+5;const x=v=>left+(v-f[0])/(f.at(-1)-f[0])*(right-left),y=v=>bottom-(v-low)/(high-low)*(bottom-top);
 for(let i=0;i<5;i++){const v=low+(high-low)*i/4;g.append(svg('line',{x1:left,x2:right,y1:y(v),y2:y(v),stroke:'#d6dfd9'}));g.append(svg('text',{x:left-8,y:y(v)+4,'text-anchor':'end'},v.toFixed(0)));}
 const ticks=width<520?3:5;for(let i=0;i<ticks;i++){const v=f[0]+(f.at(-1)-f[0])*i/(ticks-1);g.append(svg('text',{x:x(v),y:170,'text-anchor':i===ticks-1?'end':'middle'},(v/1e6).toFixed(3)));}
 const center=state.settings.frequency_hz,bw=state.settings.bandwidth_hz;g.append(svg('rect',{x:x(center-bw/2),y:18,width:x(center+bw/2)-x(center-bw/2),height:127,fill:'#086b61',opacity:.07}));
 for(const[key,color]of [['left_db','#087b70'],['right_db','#416bc4']])g.append(svg('path',{d:d[key].map((v,i)=>(i?'L':'M')+x(f[i]).toFixed(1)+','+y(v).toFixed(1)).join(' '),fill:'none',stroke:color,'stroke-width':1.5}));}
function render(s){state=s;syncSettings(s.settings);if(s.running){$('source').value=s.source;$('frequency').value=s.settings.frequency_hz/1e6;}const m=s.measurement,b=s.bearing,sim=s.source==='simulation';$('source-status').textContent=s.running?(sim?'SIMULATION':'LIVE RECEIVERS'):'Idle';$('source-status').className='badge'+(s.running?(sim?' sim':' live'):'');$('clock').textContent=s.updated_at?'Updated '+new Date(s.updated_at*1000).toLocaleTimeString():'No fresh samples';$('start').disabled=s.running||s.busy;$('stop').disabled=!s.running||s.busy;$('calibrate').disabled=!s.running||s.busy;$('calibrate').textContent=s.busy?'Calibrating…':'Calibrate at this position';$('source').disabled=s.running;$('frequency').disabled=s.running;$('pluto').disabled=!s.pluto_available||sim||s.pilot_tx?.running;pilotControls(s);
 const current=fresh(s),locked=current&&m?.pilot_detected===true;
 $('pilot-lock').textContent=!s.running?'Idle':!current?'No fresh samples':locked?'Locked':'Not detected';$('pilot-lock').className='badge'+(locked?' live':'');
 $('pilot-match').textContent=current&&m?percent(m.pilot_match_left)+' / '+percent(m.pilot_match_right):'—';
 $('pilot-cfo').textContent=locked?fmt(m.pilot_cfo_hz,0)+' Hz':'—';
 $('pilot-timing').textContent=locked?fmt(m.pilot_timing_samples,0):'—';
 for(const side of ['left','right']){const r=s.receivers?.receivers?.[side];$(side+'-health').textContent=sim&&s.running?'Simulated':!s.running?'Idle':r?.error?'Fault':r?.complete?'Stopped':r?.received_age_s>1.5?'Stale':r?.frames?'Streaming':'Connecting';}
 $('phase').textContent=fmt(m?.phase_deg)+'°';$('coherence').textContent=fmt(m?.coherence,3);$('spread').textContent=fmt(m?.phase_spread_deg)+'°';$('peak').textContent=m?fmt(m.peak_frequency_hz/1e6,3)+' MHz':'—';
 $('cal-state').textContent=s.calibration?'Calibration age '+fmt(s.calibration_age_s,0)+' / '+fmt(s.calibration.max_age_s,0)+' s':'No instrument-phase calibration';
 $('wavelength').textContent='λ = '+fmt(s.geometry.wavelength_m,3)+' m · unaliased spacing < '+fmt(s.geometry.half_wavelength_m,3)+' m';
 $('geometry-note').textContent='Conventional far-field criterion ≈ '+fmt(s.geometry.far_field_distance_m,1)+' m; emitter distance unknown.';
 let message=lastError||s.error||s.pilot_tx?.error||(s.busy?'Calibrating from the known-position source.':b?.reason)||'Start listening, then calibrate with the known-position source.';if(sim&&s.running)message='SIMULATION · '+message;
 $('notice').textContent=message;$('notice').className='notice'+(lastError||s.error||s.pilot_tx?.error?' error':b?.valid&&b?.aliases_resolvable?' good':'');
 $('export').setAttribute('aria-disabled',!m);$('export').style.pointerEvents=m?'auto':'none';drawMap(s);spectrum(m);
 $('events').replaceChildren();for(const event of [...s.events].reverse()){const li=document.createElement('li'),t=document.createElement('time');t.textContent=new Date(event.time*1000).toLocaleTimeString();li.append(t,document.createTextNode(event.message));$('events').append(li);}}
async function poll(){const request=++pollRequest;try{const r=await fetch('/api/state');if(!r.ok)throw Error('Server unavailable');const data=await r.json();if(request<pollCommitted)return;pollCommitted=request;render(data);}catch(e){if(request<pollCommitted)return;pollCommitted=request;state=null;$('candidates').textContent='Disconnected — no current observations';for(const id of ['phase','coherence','spread','peak','pilot-match','pilot-cfo','pilot-timing'])$(id).textContent='—';spectrum(null);$('export').style.pointerEvents='none';$('source-status').textContent='Disconnected';$('pilot-lock').textContent='Disconnected';$('pilot-lock').className='badge';$('pilot-start').disabled=true;$('pilot-stop').disabled=true;$('pilot-tx-status').textContent='Connection lost; pilot status unavailable.';$('notice').textContent='Connection to the local server lost. Measurements are not current.';$('notice').className='notice error';$('map-rays').replaceChildren();$('map-empty').hidden=false;$('map-empty').querySelector('strong').textContent='Connection lost';$('map-empty').querySelector('span').textContent='No current pilot observations.';}}
(async()=>{await poll();setInterval(poll,500);})();

new ResizeObserver(()=>{if(state){drawMap(state);spectrum(state.measurement);}}).observe(document.querySelector('.workspace'));
