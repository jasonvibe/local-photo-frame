(()=>{
const el=id=>document.getElementById(id), surface=el('surface');
let cfg,day,weather,signature='',lastSeen=0,lastWeather=0,loading=false,dayVersion=-1;
const get=async url=>{
 const r=await fetch(url,{cache:'no-store',signal:AbortSignal.timeout(9000)});
 if(!r.ok)throw Error(url);
 return r.json();
};
const esc=s=>String(s).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;');
const pad=n=>String(n).padStart(2,'0');
function monthGrid(t){
 const year=t.getFullYear(),m=t.getMonth();
 const cells=[...'一二三四五六日',...Array((new Date(year,m,1).getDay()+6)%7).fill('')];
 for(let i=1;i<=new Date(year,m+1,0).getDate();i++)cells.push(i);
 return '<div class="month">'+cells.map(x=>'<span class="'+(x===t.getDate()?'selected':'')+'">'+x+'</span>').join('')+'</div>';
}
function datePanel(t,theme){
 const month=['C','F'].includes(theme), weekday='星期'+'日一二三四五六'[t.getDay()];
 const lunar=cfg.lunar&&day?'<b>农历 '+day.lunar+'</b> '+day.year:'';
 const almanac=cfg.almanac&&day?'<div class="yi"><i>宜</i>'+day.good+'<br><i>忌</i>'+day.bad+'</div>':'';
 return '<div class="date"><span>'+t.getFullYear()+' 年 '+(t.getMonth()+1)+' 月</span>'+
 (month?monthGrid(t):'<strong>'+t.getDate()+'</strong>')+'<span>'+weekday+'</span></div>'+
 '<div class="detail"><time>'+pad(t.getHours())+':'+pad(t.getMinutes())+'</time>'+lunar+almanac+'</div>';
}
function sky(code){
 return code===0?'晴':code<=2?'多云':code===3?'阴':code<=48?'雾':code<=55?'毛毛雨':code<=57?'冻雨':code<=61?'小雨':code===63?'中雨':code===65?'大雨':code<=67?'冻雨':code<=77?'雪':code<=82?'阵雨':code<=86?'阵雪':'雷雨';
}
function icon(code){
 const sun='<circle cx="22" cy="20" r="13" fill="#f4b337"/>';
 const cloud='<path d="M12 40a10 10 0 1 1 1-20 14 14 0 1 1 27 3 9 9 0 1 1 0 17Z" fill="#8bafb9"/>';
 return '<svg viewBox="0 0 54 54">'+(code<3?sun:'')+(code>0?cloud:'')+(code>48?'<path d="M16 44l-3 7m14-7-3 7m14-7-3 7" stroke="#429dd2" stroke-width="4"/>':'')+'</svg>';
}
function forecast(){
 const w=weather;
 if(!w||w.city!==cfg.city)return '<div>'+cfg.city+' · '+(loading?'天气更新中':'天气暂不可用')+'</div>';
 const cached=Date.now()/1000-w.at>1900;
 const days=w.forecast.map(([date,code,hi,lo],i)=>'<div>'+(!i&&!cached?'今天':'周'+'日一二三四五六'[new Date(date+'T12:00').getDay()])+icon(code)+hi+'/'+lo+'°</div>').join('');
 return '<div class="temp">'+icon(w.code)+'<strong>'+w.temp+'°</strong><b>'+w.city+' · '+sky(w.code)+'</b></div>'+
 '<div class="metrics">'+(cached?'缓存 · '+new Date(w.at*1000).toLocaleString('zh-CN'):'体感 '+w.feel+'°　湿度 '+w.humidity+'%　风速 '+w.wind+' km/h')+'</div><div class="week">'+days+'</div>';
}
function reminders(theme){
 return Object.entries({festival:'节日 · 节气',birthday:'家人生日',event:'家庭提醒'}).filter(([k])=>cfg[k]).map(([k,title])=>{
 const list=(day?.[k]||[]).slice(0,'GH'.includes(theme)?2:1);
 return '<section><h3>'+title+'</h3>'+(list.length?list.map(([name,days])=>'<div><span>'+esc(name)+'</span><b class="'+(days?'':'now')+'">'+(days?days+' 天后':'今天')+'</b></div>').join(''):'<div>暂无</div>')+'</section>';
 }).join('');
}
function paint(){
 if(!cfg)return;
 const theme=cfg.mode==='calendar'||!meta.size?'H':cfg.mode==='photo'?'P':cfg.theme;
 const t=new Date(),key=[theme,cfg.version,t.toDateString(),t.getHours(),t.getMinutes(),day?.day,weather?.at,loading].join('/');
 if(key===signature)return;
 signature=key;
 const footer=reminders(theme);
 const artistic='IJKLM'.includes(theme);
 const classes=[theme,artistic?'artistic':'',!footer?'no-events':'',cfg.weather?'':'dry',cfg.layout==='portrait'?'portrait':''].join(' ');
 const changed=surface.className!==classes||layout!==cfg.layout;
 surface.className=classes;
 surface.style.setProperty('--fit',cfg.fit);
 renderCollection({surface,theme,cfg,t,day,weather,loading,esc,pad,sky,icon,monthGrid});
 el('calendar').innerHTML=datePanel(t,theme);
 el('weather').innerHTML=cfg.weather?forecast():'';
 el('upcoming').innerHTML=footer;
 paused=theme==='H';
 layout=cfg.layout;
 if(changed&&!paused){regroup();index=0;show(true)}
}
window.onPlaylist=paint;
async function updateWeather(){
 loading=true;lastWeather=Date.now();
 try{weather=await get('/api/weather')}catch{}finally{loading=false;paint()}
}
async function tick(){
 try{
 const {config}=await get('/api/frame');
 const changed=cfg?.version!==config.version;
 const t=new Date();
 cfg=config;
 if(cfg.weather&&!loading&&(changed||Date.now()-lastWeather>(weather?.at?300000:120000)))updateWeather();
 if(dayVersion!==cfg.version||day?.day!==[t.getFullYear(),pad(t.getMonth()+1),pad(t.getDate())].join('-')){
   day=await get('/api/day');dayVersion=cfg.version;signature='';
 }
 paint();
 if(['127.0.0.1','localhost','[::1]'].includes(location.hostname)&&(changed||Date.now()-lastSeen>15000)){
 const r=await fetch('/api/frame/seen',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({version:cfg.version}),signal:AbortSignal.timeout(3000)});
 if(r.ok)lastSeen=Date.now();
 }
 }catch(error){console.warn(error);paint()}finally{setTimeout(tick,2000)}
}
tick();
})();
