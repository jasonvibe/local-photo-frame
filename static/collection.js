const renderCollection=(()=>{
const many=(n,f)=>Array.from({length:n},(_,i)=>f(i)).join('');
const svg=(view,body,c='')=>'<svg class="'+c+'" viewBox="'+view+'" aria-hidden="true">'+body+'</svg>';
const sun=svg('0 0 60 60','<circle cx="30" cy="30" r="15" fill="currentColor"/>'+many(12,i=>'<path d="M30 3v6" stroke="currentColor" stroke-width="3.6" stroke-linecap="round" transform="rotate('+i*30+' 30 30)"/>'),'sun');
const icons=['M12 2v20M3 7l18 10M3 17L21 7M9 4l3 3 3-3M9 20l3-3 3 3M4 10l4-1-1-4M20 10l-4-1 1-4M4 14l4 1-1 4M20 14l-4 1 1 4','M3 21V12Q3 10 5 10H19Q21 10 21 12V21ZM3 15q3 4 6 0 3 4 6 0 3 4 6 0M7 10V6M12 10V4M17 10V6','M12 21L3 12C-3 4 8 0 12 7C16 0 27 4 21 12Z'];
const tile=svg('0 0 80 80','<rect x="1" y="1" width="78" height="78" fill="#f9f1da"/>'+many(4,i=>'<g transform="rotate('+90*i+' 40 40)"><path d="M4 4H34Q16 9 10 27L4 34Z" fill="#138581"/><path d="M40 34Q20 15 40 4Q60 15 40 34" fill="#11504e"/><path d="M40 30Q31 19 40 13Q49 19 40 30M14 14Q36 15 31 31Q15 36 14 14" fill="#db8a42"/><path d="M16 16L29 29" stroke="#fff1cc" stroke-width="2"/></g>')+'<circle cx="40" cy="40" r="8" fill="#128789"/><circle cx="40" cy="40" r="4" fill="#ffe5a3"/>');
const border='<div class="tiles">'+tile.repeat(18)+'</div>';
function hills(){
 let seed=142,rand=()=>((seed=seed*16807%2147483647)/2147483647);
 return svg('0 0 600 340','<circle cx="406" cy="102" r="52" fill="#cb6446"/>'+many(6,i=>{
 let noise=0;
 return '<path fill="'+['#c7cfc7','#aabcb7','#859f9d','#628788','#3e6569','#24444b'][i]+'" d="M0 340 '+many(301,j=>{noise=noise*.86+rand()*5-2.5;return 'L'+j*2+' '+(137+i*33+32*Math.sin(j/42+i*2)+14*Math.sin(j/19+i)+noise).toFixed(1)})+'L600 340Z"/>'})+'<path d="M152 82q13-2 18 7 7-13 22-14m18-21q8-2 12 5 6-9 15-9m22 51q6-2 10 4 3-6 10-7" stroke="#274545" stroke-width="3" fill="none"/>','hills')
}
const smile=svg('0 0 120 120','<path d="'+many(36,i=>{let a=i*Math.PI/18,r=i%2?45:58;return (i?'L':'M')+(60+r*Math.cos(a))+' '+(60+r*Math.sin(a))})+'Z" fill="#ffd33e" stroke="#292048" stroke-width="2.4" stroke-linejoin="round"/><g fill="#292048"><ellipse cx="47" cy="49" rx="4" ry="9"/><ellipse cx="73" cy="49" rx="4" ry="9"/></g><path d="M36 65Q60 98 84 65" fill="none" stroke="#292048" stroke-width="5" stroke-linecap="round"/>','smile');
const clock=svg('0 0 200 200','<circle cx="100" cy="100" r="99" fill="#fff"/>'+many(60,i=>'<path transform="rotate('+i*6+' 100 100)" d="M100 5v'+(i%5?7:19)+'" stroke="#16191b" stroke-width="'+(i%5?1.6:5)+'"/>')+'<path d="M100 112V44" transform="rotate(0 100 100)" stroke="#111" stroke-width="9"/><path d="M100 114V20" transform="rotate(0 100 100)" stroke="#111" stroke-width="6"/><g transform="rotate(0 100 100)" fill="#ed3025"><path d="M100 118V27" stroke="#ed3025" stroke-width="2"/><circle cx="100" cy="33" r="8"/><circle cx="100" cy="100" r="5"/></g>','clock');
const landscape=hills();
const art=document.createElement('article');
art.id='art';
function hands(){
 const dial=art.querySelector('.clock');
 if(!dial||!art.isConnected)return;
 const now=new Date(),s=now.getSeconds(),m=now.getMinutes()+s/60;
 const angles=[(now.getHours()%12+m/60)*30,m*6,s*6];
 dial.querySelectorAll('path[stroke-width="9"],path[stroke-width="6"],g').forEach((hand,i)=>{
   hand.setAttribute('transform','rotate('+angles[i]+' 100 100)');
 });
}
setInterval(hands,1000);
return ({surface,theme,cfg,t,day,weather,loading,esc,pad,sky,icon,monthGrid})=>{
 const index='IJKLM'.indexOf(theme);
 const slot=document.getElementById('window'),badge=document.getElementById('manage-code');
 if(index<0){
   if(art.isConnected){
     surface.prepend(slot);
     surface.after(badge);
     art.remove();
   }
   return;
 }
 const date=t.getDate(),month=t.getMonth()+1,year=t.getFullYear();
 const weekDay='星期'+'日一二三四五六'[t.getDay()];
 const lunar=cfg.lunar&&day?day.lunar:'';
 const zodiac=lunar?day.year.slice(0,3):'';
 const stamp='<time>'+pad(t.getHours())+':'+pad(t.getMinutes())+'</time>';
 const w=cfg.weather&&weather?.city===cfg.city?weather:null;
 const cached=w&&Date.now()/1000-w.at>1900;
 const city=cfg.weather?esc(cfg.city):'';
 const skyText=w?(cached?'缓存':sky(w.code)):cfg.weather?(loading?'更新中':'离线'):'';
 const temperature=w?'<b>'+w.temp+'°</b>':'';
 const glyph=w?(w.code===0?sun:icon(w.code)):'';
 const forecast=w?'<div class="strip">'+w.forecast.map(([iso,code,high],i)=>
   '<div>'+(!i&&!cached?'今':'日一二三四五六'[new Date(iso+'T12:00').getDay()])+icon(code)+high+'°</div>').join('')+'</div>':'';
 const events='<div class="events">'+['festival','birthday','event'].map((key,i)=>{
   if(!cfg[key])return '';
   const [name,n]=day?.[key]?.[0]||[['节日节气','家人生日','家庭提醒'][i],null];
   const symbol=svg('0 0 24 24','<path d="'+icons[i]+'" stroke="currentColor" fill="none" stroke-width="1.65" stroke-linejoin="round" stroke-linecap="round"/>');
   return '<div>'+symbol+'<span>'+esc(name)+'</span><small>'+(n===null?'暂无':n===0?'今天':n+' 天后')+'</small></div>';
 }).join('')+'</div>';
 const yearText=String(year).split('').map(n=>'〇一二三四五六七八九'[n]).join('');
 const monthText='一 二 三 四 五 六 七 八 九 十 十一 十二'.split(' ')[month-1];
 const pages=[
 ()=>border+'<section><div class="dateBlock"><strong>'+date+'</strong><div>'+year+' 年 '+month+' 月<br><b>'+weekDay+'</b><br>'+zodiac+' '+lunar+'</div></div><div class="forecast"><header>'+city+' '+skyText+glyph+temperature+stamp+'</header>'+forecast+'</div></section>',
 ()=>'<header><b>●　家庭影集</b>'+stamp+'<span>'+t.toLocaleString('en-US',{month:'short'}).toUpperCase()+'　'+pad(date)+' / '+year+'</span></header><section><div class="code">35<span>mm</span><br>400</div><div class="filmday"><strong>'+pad(month)+'.'+pad(date)+'</strong><span>'+weekDay+'<br>'+lunar+'</span></div><div class="filmweather">'+glyph+temperature+(city?'<span>'+city+'<br>'+skyText+'</span>':'')+'</div></section>',
 ()=>'<section>'+landscape+'<div class="year">'+yearText+'年　'+monthText+'月</div><strong>'+date+'</strong><b>'+weekDay+'</b>'+(lunar?'<div class="red">'+zodiac.slice(0,2)+'</div><div class="lunar">农历'+lunar+'</div>':'')+'<div class="climate">'+stamp+glyph+city+' '+skyText+' '+temperature+'</div></section>',
 ()=>'<header>'+stamp+'<div>'+city+'　'+skyText+'　'+temperature+'</div></header><section>'+smile+'<div class="ticket"><b>'+month+' 月　'+weekDay+'</b><strong>'+date+'</strong>'+(lunar?'农历'+lunar:year+' 年')+'</div>'+events+'</section>',
 ()=>'<section>'+clock+'<div class="swissdate"><strong>'+date+'</strong><div>'+year+'.'+pad(month)+'<br>'+weekDay+'</div></div>'+monthGrid(t).replace('class="month"','class="gridMonth"')+'<div class="city">'+glyph+city+' '+skyText+' '+temperature+'</div></section><header>'+stamp+zodiac+' '+lunar+'</header>'
 ];
 art.className='t'+index;
 art.innerHTML='<figure></figure>'+pages[index]()+(index===3?'':events)+'<div class="dock"></div>';
 art.querySelector('figure').append(slot);
 art.querySelector('.dock').append(badge);
 if(!art.isConnected)surface.append(art);
 hands();
};
})();
