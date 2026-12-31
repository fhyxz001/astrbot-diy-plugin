'use strict';
const $ = selector => document.querySelector(selector);
const icons = {
  search:'M17 17l4 4 M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 0 1 15 0',
  help:'M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0 M9 9a3 3 0 1 1 4.5 2.6c-1.5.8-1.5 1.3-1.5 2.4 M12 17h.01',
  forum:'M5 3h14q2 0 2 2v11q0 2-2 2h-8l-6 4v-4q-2 0-2-2V5q0-2 2-2 M7 8h10 M7 12h6',
  paint:'M9 14 18.5 3.5Q21 1 22 3.5Q22.5 5 21 6.5L11 17 M2 21c5 1 10 0 9-5-1-4-6-3-6 1q0 3-3 4Z',
  image:'M5 4h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V6q0-2 2-2 M3 17l5-5 4 4 4-5 5 6 M11.5 8.5a1.5 1.5 0 1 1-3 0 1.5 1.5 0 0 1 3 0',
  book:'M12 6Q8 3 2 5v14q6-2 10 1 4-3 10-1V5q-6-2-10 1v14',
  download:'M12 3v12m-5-5 5 5 5-5 M4 15v4q0 2 2 2h12q2 0 2-2v-4',
  folder:'M3 6q0-2 2-2h5l2 3h7q2 0 2 2v9q0 2-2 2H5q-2 0-2-2ZM3 10h18',
  weather:'M6 20a4 4 0 1 1 .5-8 5.5 5.5 0 0 1 10.6 1 3.5 3.5 0 1 1 .9 7H6ZM11 7a5 5 0 0 1 9 4M16 1v2M8 4l1 1M22 4l-1 1',
  migrate:'M3 8h17l-4-4M21 16H4l4 4',undo:'M4 10h10a6 6 0 1 1 0 12h-3 M9 5l-5 5 5 5',check:'M4 12l5 5L20 6',close:'M5 5l14 14M5 19 19 5',
  ok:'M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0 M7.5 12l3 3 6-6',
  lock:'M7 10V7a5 5 0 1 1 10 0v3 M5 10h14v11H5Z M12 14v3',
  heart:'M12 21 3.5 12a5.6 5.6 0 1 1 8.5-7 5.6 5.6 0 1 1 8.5 7Z',
  pages:'M8 3h12v14H8ZM4 7v14h12',font:'M4 6V4h16v2 M12 4v16m-4 0h8',
  eye:'M2 12Q12-3 22 12 12 27 2 12ZM15 12a3 3 0 1 1-6 0 3 3 0 0 1 6 0',
  hidden:'M3 3l18 18M9 5Q16 3 22 12l-3 4M5 8l-3 4q6 9 14 6M10 10a3 3 0 0 0 4 4',
  chevron:'M6 9l6 6 6-6',
};
function el(tag, cls, text){const node=document.createElement(tag);if(cls) node.className=cls;if(text!=null) node.textContent=text;return node;}
function icon(name){const i=el('i');i.setAttribute('aria-hidden','true');i.innerHTML=`<svg viewBox="0 0 24 24"><path d="${icons[name]}"/></svg>`;return i;}
function button(text, cls, action, tooltip){const b=el('button',cls,text);b.type='button';b.onclick=action;if(tooltip){b.title=tooltip;b.setAttribute('aria-label',tooltip);}return b;}
for(const i of document.querySelectorAll('[data-icon]')) i.replaceWith(icon(i.dataset.icon));
for(const [x,y,w,r] of [[1,22,17,-24],[22,4,18,45],[28,16,12,25],[55,8,17,-40],[76,21,21,12],[79,32,11,130],[93,12,19,10],[97,42,21,140],[96,55,10,-20],[75.5,58,15,10],[78,75,18,85],[90,83,20,-48],[96,91,32,32],[74,93,15,12],[12,96,20,-15],[3,82,16,34],[22,89,12,120],[36,94,19,35],[65,98,24,-30]]){
  const p=el('b');p.style.cssText=`left:${x}%;top:${y}%;width:${w}px;transform:rotate(${r}deg)`;$('.petals').append(p);
}
const groups=[
 ['论坛资讯','forum',{nga:'NGA 帖子',forum:'论坛推送'}],
 ['绘图工坊','paint',{gpt:'ChatGPT2API',prompt:'提示词工坊'}],
 ['图片搜索','image',{sharemoe:'ShareMoe'}],
 ['智能联动','heart',{linkage:'功能联动开关',mangapilot:'MangaPilot 接口',rangpic:'公共图床'}],
 ['漫画书架','book',{suread:'Suwayomi 阅读',library:'本地漫画库',copy:'拷贝漫画'}],
 ['资源下载','download',{azusa:'梓喵 PT',pan:'盘搜 115',gofile:'GoFile',rank:'排行榜'}],
 ['文件监听','folder',{watch:'目录与通知'}],['天气提醒','weather',{weather:'高德天气'}],
 ['配置迁移','migrate',{migration:'旧版插件'}]
];
const sections={
 prompt:{
  common:['default_strategy','enhancement_level','converter_provider','use_characters','allow_group'],
  advanced:['convert_timeout','convert_retries','convert_cache','detect_tags','custom_characters','tag_validation','online_tag_check','tag_dedup','tag_normalize','tag_conflicts','max_tags','tag_whitelist','template_enhancement','template_english_natural','template_danbooru']
 },
 linkage:{
  common:['enabled','search_mode','natural_mode','local_check','copy_first','forum_expand','image_bridge','download_center','manga_updates','daily_briefing'],
  advanced:['local_first','pan_fallback','pan_transfer','refresh_library','download_notify','briefing_time','quiet_hours','timezone','notify_polish','notify_provider','image_cache_mib','vision_provider']
 },
 mangapilot:{
  common:['base_url','use_for_library','use_for_suread','local_reader'],
  advanced:['username','password','token','timeout']
 },
 rangpic:{
  common:['base_url','token','username','password','sharemoe','forum','rank'],
  advanced:['proxy_url','timeout','expires_hours']
 }
};
const hintModules=new Set(['linkage','mangapilot','rangpic','prompt']);
const shortNames={cookie:'登录 Cookie',hot_count:'热门评论条数',pages:'读取页数',font_path:'中文字体路径',base_url:'服务地址',api_key:'API Key',model_index:'绘图模型',edit_model_index:'改图模型',trigger_keywords:'触发关键词',allowed_user_ids:'用户白名单',open_download_key:'下载密钥',qb_api_key:'API 密钥',qb_url:'qBittorrent 地址',allowed_umos:'允许的私聊会话',user_agent:'User-Agent',proxy_url:'出站代理',per_page:'每页条数',confirm_before_push:'推送前确认',download_subdir:'下载子目录',image_host_password:'图床密码',image_host_username:'图床账号',image_host_token:'图床令牌',image_host_base_url:'图床地址',client_name:'客户端名称'};
const labelOf=(key,s)=>shortNames[key]||s.description.replace(/（可选）|（必填）/g,'').split(/[，；。]/)[0];
const bridge=window.AstrBotPluginView || window.AstrBotPluginPage;
let data, draft, current='nga', busy=false, timer, revision, revisionText='已保存', invalid=new Map(), changes=new Map(), advancedOpen=new Set();
function tierOf(module,key){const cfg=sections[module];if(!cfg||(module!=='linkage'&&key==='enabled'))return null;return cfg.common.includes(key)?'common':'advanced';}
function updateAdvancedBadge(){
 const badge=$('#fields .adv-dirty');if(!badge)return;
 let n=0;for(const [m,k] of changes.values())if(m===current&&tierOf(m,k)==='advanced')n++;
 badge.hidden=!n;badge.textContent=n?`${n} 项未保存`:'';
}
function notice(msg){clearTimeout(timer);$('#toast').textContent=msg;$('#toast').hidden=false;timer=setTimeout(()=>$('#toast').hidden=true,3700);}
function summary(){
 const count=changes.size;
 $('#reset').disabled=busy||!(count||invalid.size);$('#save').disabled=busy||!!invalid.size;
 const t=invalid.size?'请检查输入':busy?'正在保存…':count?`${count} 项未保存`:revisionText;
 $('#state').replaceChildren(...(count||invalid.size||busy?[]:[icon('ok')]),document.createTextNode(t));
 updateAdvancedBadge();
}
function mark(module,key,value){
 const id=module+'.'+key;draft[module][key]=value;
 if(JSON.stringify(value)===JSON.stringify(data.values[module][key]))changes.delete(id);else changes.set(id,[module,key]);
 summary();
}
function toggle(checked,label,change){const btn=button('','switch',()=>{checked=!checked;btn.setAttribute('aria-checked',checked);change(checked)});btn.setAttribute('role','switch');btn.setAttribute('aria-label',label);btn.setAttribute('aria-checked',checked);return btn;}
function ask(question,detail){return new Promise(resolve=>{const box=$('#confirm');$('#question').textContent=question;$('#detail').textContent=detail;box.returnValue='cancel';box.onclose=()=>resolve(box.returnValue==='ok');box.showModal();});}
function field(module,key,s,value,onEdit,prefix=''){
 const title=labelOf(key,s), name=prefix+key, id=module+'-'+name, row=el('div','row');row.dataset.field=key;const label=el('label','',title);label.htmlFor=id;row.append(label);
 if(module==='nga')label.prepend(icon(({cookie:'lock',hot_count:'heart',pages:'pages',font_path:'font'})[key]));
 if(s.hint&&!s.secret){label.title=s.hint;if(hintModules.has(module))label.append(el('p','hint',s.hint));}
 const write=v=>{invalid.delete(id);onEdit(v);};
 const invalidInput=()=>{invalid.set(id,true);summary()};
 let control;
 if(s.type==='bool'){
  control=toggle(value,title,write);row.append(control);
 }else if(s.type==='template_list'){
  row.classList.add('wide');const [kind,tmpl]=Object.entries(s.templates)[0];let list=structuredClone(value||[]);
  const update=()=>write(structuredClone(list));
  list.forEach((obj,index)=>{const card=el('div','subrow'),header=el('div','subhead',tmpl.name+' '+(index+1));
   header.append(button('移除','',async()=>{if(await ask('移除这一项？','保存后生效。')){list.splice(index,1);update();render(current,true)}}));card.append(header);
   for(const [k,v] of Object.entries(tmpl.items))card.append(field(module,k,v,obj[k]??v.default,val=>{obj[k]=val;update()},name+index+'-'));
   row.append(card);
  });
  control=button('＋ 添加'+tmpl.name,'new',()=>{const item={__template_key:kind};for(const [k,v] of Object.entries(tmpl.items))item[k]=v.default;list.push(item);update();render(current,true);$('#fields').querySelector(`[data-field="${key}"] .new`).scrollIntoView({block:'nearest'})});row.append(control);
 }else if(s.options){
  control=el('select');const choices=s.options.slice();if(!choices.includes(value))choices.push(value);
  choices.forEach((item,i)=>control.add(new Option(s.labels?.[i]||String(item),String(i),false,item===value)));
  control.onchange=()=>write(choices[control.selectedIndex]);row.append(control);
 }else if(s.secret){
  const wrap=el('div','secret');control=el('input');control.type='password';control.autocomplete='new-password';control.spellcheck=false;
  const present=data.configured[module]?.includes(key);control.value=value??'';
  control.placeholder=value===''&&present?'保存后清除':present?'••••••••••••••••':'输入'+title;
  const show=button('','',()=>{control.type=control.type==='password'?'text':'password';show.replaceChildren(icon(control.type==='password'?'eye':'hidden'));control.focus()},'显示或隐藏新输入的内容');show.append(icon('eye'));
  const clear=button('','erase',async()=>{if(await ask('清除'+title+'？','保存后原凭证将被移除。')){control.value='';control.placeholder='保存后清除';write('')}},'清除凭证');clear.append(icon('close'));
  control.oninput=()=>{control.placeholder=present?'••••••••••••••••':'输入'+title;write(control.value||null)};
  wrap.append(control);if(present)wrap.append(clear);wrap.append(show);row.append(wrap);
 }else if(s.type==='int'||s.type==='float'){
  control=el('input');control.type='number';control.step=s.slider?.step??(s.type==='int'?1:'any');control.value=value;
  let sync=()=>{};
  if(s.slider){const slider=el('div','slider'),range=el('input'),step=el('div','step');range.type='range';range.setAttribute('aria-label',title+'滑块');
   for(const k of ['min','max','step'])if(s.slider[k]!=null)control[k]=range[k]=s.slider[k];
   sync=()=>{range.value=control.value;range.style.setProperty('--fill',`${100*(range.valueAsNumber-Number(range.min))/(Number(range.max)-Number(range.min))}%`)};sync();
   range.oninput=()=>{control.value=range.value;control.oninput()};
   step.append(button('−','',()=>{control.stepDown();control.oninput()},'减少'+title),control,button('+','',()=>{control.stepUp();control.oninput()},'增加'+title));slider.append(range,step);row.append(slider);
  }else row.append(control);
  control.required=true;control.oninput=()=>{sync();if(control.checkValidity())write(control.valueAsNumber);else invalidInput()};
 }else if(s.type==='list'||s.type==='text'){
  row.classList.add('wide');control=el('textarea');control.rows=3;control.value=s.type==='list'?value.join('\n'):value;control.placeholder=s.type==='list'?'每行一项':'请输入';control.oninput=()=>write(s.type==='list'?control.value.split('\n').map(v=>v.trim()).filter(Boolean):control.value);row.append(control);
 }else{
  control=el('input');control.value=value??'';control.autocomplete='off';control.placeholder=key==='font_path'?'自动检测系统字体':'未设置';control.oninput=()=>write(control.value);row.append(control);
 }
 control.id=id;
 if(key==='cookie'&&module==='nga')row.classList.add('wide');
 if(key==='import_once') {const outer=el('div');outer.append(row,el('p','hint','重载时备份当前配置并导入旧插件设置。已修改的分组会保留。'));return outer;}
 return row;
}
function render(key,keep=false){
 if(busy)return;
 if(invalid.size&&!keep){notice('请先修正超出范围的数值');const bad=$('#fields input:invalid');if(bad){const det=bad.closest('details');if(det){det.open=true;advancedOpen.add(current);}bad.focus();}return;}
 const scroller=$('#fields'), top=scroller.scrollTop;invalid.clear();current=key;const index=groups.findIndex(g=>key in g[2]);const [title,,tabs]=groups[index];
 $('#panel').dataset.module=key;$('#title').textContent=title;
 document.querySelectorAll('.nav').forEach((b,i)=>b.setAttribute('aria-current',i===index?'true':'false'));
 const sel=$('.nav[aria-current=true]');if(innerWidth<736)sel.scrollIntoView({block:'nearest',inline:'nearest'});
 $('#tabs').replaceChildren();for(const [id,text] of Object.entries(tabs)){
  const b=button(text,'',()=>render(id));b.setAttribute('role','tab');b.tabIndex=id===key?0:-1;b.onkeydown=e=>{if(!['ArrowLeft','ArrowRight','Home','End'].includes(e.key))return;e.preventDefault();const ids=Object.keys(tabs);const next=e.key==='Home'?0:e.key==='End'?ids.length-1:(ids.indexOf(id)+(e.key==='ArrowRight'?1:-1)+ids.length)%ids.length;render(ids[next]);$('#tabs [aria-selected=true]').focus()};b.setAttribute('aria-selected',id===key);b.setAttribute('aria-controls','fields');$('#tabs').append(b);
 }
 $('#tabs [aria-selected=true]').scrollIntoView({block:'nearest',inline:'nearest'});
 const spec=data.schema[key].items;$('#enable').replaceChildren();
 const moduleToggle=key!=='linkage'&&spec.enabled;
 if(moduleToggle){const label=el('span','',draft[key].enabled?'已启用':'未启用');$('#enable').append(label,toggle(draft[key].enabled,'启用'+tabs[key],v=>{label.textContent=v?'已启用':'未启用';mark(key,'enabled',v)}));}
 scroller.replaceChildren();
 const cfg=sections[key];
 if(cfg){
  const visible=Object.keys(spec).filter(id=>id!=='enabled'||!moduleToggle);
  const commonKeys=cfg.common.filter(id=>visible.includes(id));
  const advancedKeys=[...cfg.advanced.filter(id=>visible.includes(id)),...visible.filter(id=>!cfg.common.includes(id)&&!cfg.advanced.includes(id))];
  if(commonKeys.length){
   const sec=el('div','sec-group'),head=el('div','sec-title');head.append(el('span','','常用设置'),el('b'));sec.append(head);
   for(const id of commonKeys)sec.append(field(key,id,spec[id],draft[key][id],v=>mark(key,id,v)));
   scroller.append(sec);
  }
  if(advancedKeys.length){
   const details=el('details','advanced');details.open=advancedOpen.has(key);
   details.ontoggle=()=>{if(details.open)advancedOpen.add(key);else advancedOpen.delete(key);};
   const sum=el('summary');sum.append(el('span','','高级设置'),el('span','adv-count',`${advancedKeys.length} 项`));
   const dirty=el('span','adv-dirty');dirty.hidden=true;sum.append(dirty,el('b'),icon('chevron'));
   const body=el('div','advanced-body');
   for(const id of advancedKeys)body.append(field(key,id,spec[id],draft[key][id],v=>mark(key,id,v)));
   details.append(sum,body);scroller.append(details);
  }
 }else{
  for(const [id,s] of Object.entries(spec))if(id!=='enabled'||!moduleToggle)scroller.append(field(key,id,s,draft[key][id],v=>mark(key,id,v)));
 }
 scroller.scrollTop=keep?top:0;$('#panel').setAttribute('aria-busy','false');summary();
}
function load(payload){data=payload;revision=data.revision;draft=structuredClone(data.values);changes.clear();invalid.clear();const modules=Object.keys(data.schema).filter(key=>!['linkage','migration','mangapilot','rangpic','prompt'].includes(key)).length;$('#version').textContent='版本 '+data.version+'　·　'+modules+' 个模块';render(current,true)}
async function save(){
 if(!data||busy||invalid.size)return;
 if(!changes.size){notice('设置已是最新');return;}
 const patch={};for(const [m,k] of changes.values())(patch[m]??={})[k]=draft[m][k];
 if(patch.migration?.import_once&&!await ask('导入旧插件配置？','重载后执行一次，保留已修改的分组。'))return;
 busy=true;$('#shell').inert=true;summary();
 try{const next=await Promise.race([bridge.apiPost('settings/save',{revision,patch}),new Promise((_,reject)=>setTimeout(()=>reject(Error('timeout')),20000))]);busy=false;revisionText='已保存 · 待重载';load(next);notice('已保存，请在 AstrBot 重载丛雨工具箱');}
 catch(e){notice(e.message==='timeout'?'等待超时，请刷新确认保存结果。':e.message?.includes('变动')?'设置已在别处变动，请刷新后重试':'保存失败，请检查输入和连接。');}
 finally{busy=false;$('#shell').inert=false;summary()}
}
function find(){const q=$('#query').value.trim().toLowerCase(), list=$('#results');list.replaceChildren();
 for(const [title,,tabs] of groups)for(const [key,tab] of Object.entries(tabs)){
  const items=Object.entries(data.schema[key].items);
  for(const [id,s] of items){const label=labelOf(id,s);if(![label,title,key,id,tab,s.description].join(' ').toLowerCase().includes(q))continue;
   const tier=tierOf(key,id), tierLabel=tier==='common'?' · 常用设置':tier==='advanced'?' · 高级设置':'';
   const b=button(q?label:tab,'',()=>{$('#finder').close();if(tier==='advanced')advancedOpen.add(key);render(key);const row=$(`[data-field="${id}"]`);if(q&&row){const det=row.closest('details');if(det){det.open=true;advancedOpen.add(key);}row.scrollIntoView({block:'nearest'});row.classList.add('flash');setTimeout(()=>row.classList.remove('flash'),1350)}});b.prepend(el('small','',title+(q?' / '+tab+tierLabel:'')));list.append(b);if(!q)break;
  }
 }if(!list.children.length)list.append(el('p','empty','没有匹配的设置'));
}
$('#search').onclick=()=>{if(!data||busy)return;$('#query').value='';find();$('#finder').showModal();$('#query').focus()};$('#query').oninput=find;
$('#query').onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();$('#results button')?.click()}};
$('#save').onclick=save;$('#reset').onclick=async()=>{if(await ask('撤销全部修改？','将恢复到上次保存的设置。'))load(data)};
$('#help').onclick=()=>$('#about').showModal();document.addEventListener('keydown',e=>{if(!(e.ctrlKey||e.metaKey)||document.querySelector('dialog[open]'))return;if(['k','s'].includes(e.key.toLowerCase())){e.preventDefault();if(e.key.toLowerCase()==='s')save();else $('#search').click()}});
window.addEventListener('beforeunload',e=>{if(changes.size){e.preventDefault();e.returnValue=''}});
async function init(){
 try{
  if(!bridge)throw Error();const payload=await Promise.race([(async()=>{await bridge.ready();return bridge.apiGet('settings')})(),new Promise((_,reject)=>setTimeout(()=>reject(Error('timeout')),12000))]);
  groups.forEach(([name,glyph,tabs],i)=>{const b=button(name,'nav',()=>render(Object.keys(tabs)[0]));b.prepend(icon(glyph));$(i===groups.length-1?'#manage':'nav').append(b)});
  load(payload);
 }catch{ $('#fields').replaceChildren(el('p','empty','请从 AstrBot 的插件页面打开。'),button('重新读取','soft',()=>location.reload()));$('#panel').setAttribute('aria-busy','false'); }
}
init();
