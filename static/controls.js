(()=>{
const form=document.querySelector('#appearance'), fields=form.elements;
const status=document.querySelector('#sync'), note=document.querySelector('#applied');
const save=form.querySelector('.save'),rows=document.querySelector('#reminders');
let config;
function add(row={type:'birthday',title:'',day:''}){
 const item=document.createElement('fieldset');
 item.innerHTML=`<select aria-label="类型"><option value="birthday">生日</option><option value="event">事件提醒</option></select><button type="button">移除</button>
 <input required type="text" placeholder="例如 妈妈生日" maxlength="32"><input required type="date" min="1901-01-01" max="2099-12-31">
 <label><input type="checkbox">每年重复</label><label><input type="checkbox">按农历</label>`;
 const [type,title,day,annual,lunar]=item.querySelectorAll('select,input');
 type.value=row.type;title.value=row.title;day.value=row.day;annual.checked=!!row.yearly;lunar.checked=!!row.lunar;
 function update(){
   annual.disabled=type.value==='birthday';
   if(annual.disabled)annual.checked=true;
   lunar.disabled=!annual.checked;
   if(lunar.disabled)lunar.checked=false;
 }
 type.onchange=annual.onchange=update;update();
 item.querySelector('button').onclick=()=>item.remove();
 item.value=()=>({type:type.value,title:title.value.trim(),day:day.value,yearly:annual.checked,lunar:lunar.checked});
 rows.append(item);
}
document.querySelector('#new-entry').onclick=()=>add();
function report(data){
 const {screen,config:c}=data;
 const t=new Date(screen.at*1000);
 status.textContent='v'+c.version+' · '+(c.version!==config.version?'请刷新页面':!screen.at||Date.now()-t>35000?'等待屏幕连接':screen.version!==c.version?'待同步':'已同步 '+t.toLocaleTimeString());
}
async function poll(){
 try{
 const data=await (await fetch('/api/frame',{cache:'no-store'})).json();
 if(!config){
   config=data.config;
   for(const city of data.cities)fields.city.add(new Option(city,city));
   for(const [key,v] of Object.entries(config)){
     if(!fields[key])continue;
     if(typeof v==='boolean')fields[key].checked=v;else fields[key].value=v;
   }
   config.entries.forEach(add);save.disabled=false;
 }
 report(data);
 }catch{status.textContent='连接中断，自动重试中'}
}
form.onsubmit=async e=>{
 e.preventDefault();save.disabled=true;note.textContent='正在保存…';
 const next={...config,entries:[...rows.children].map(x=>x.value())};
 for(const k of Object.keys(config))if(fields[k])next[k]=typeof config[k]==='boolean'?fields[k].checked:fields[k].value;
 try{
 const r=await fetch('/api/frame',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(next)});
 if(!r.ok)throw Error(r.status===409?'页面已过期，请刷新后重试':'保存失败，请检查日期和名称后重试');
 const data=await r.json();config=data.config;report(data);note.textContent='已保存，屏幕同步情况见上方。';
 }catch(err){note.textContent=err.message}finally{save.disabled=false}
};
poll();setInterval(()=>{if(!document.hidden)poll()},3000);
})();
