(function(){
  var root=document.documentElement, saved=null;
  try{saved=localStorage.getItem('cpl_theme')}catch(e){}
  root.dataset.theme=saved||(matchMedia('(prefers-color-scheme: light)').matches?'light':'dark');
  document.addEventListener('DOMContentLoaded',function(){
    var b=document.createElement('button'); b.type='button'; b.className='cpl-toggle';
    function label(){b.textContent=root.dataset.theme==='light'?'🌙 Dark':'☀️ Light'}
    b.onclick=function(){
      root.dataset.theme=root.dataset.theme==='light'?'dark':'light';
      try{localStorage.setItem('cpl_theme',root.dataset.theme)}catch(e){}
      label();
    };
    label(); (document.querySelector('.hdr-right')||document.body).appendChild(b);
    var sub=document.querySelector('#page-landing .subtitle');
    if(!sub) return;
    for(var i=0;i<14;i++){
      var s=document.createElement('span'), d=6+Math.random()*16;
      s.className='cpl-bubble';
      s.style.cssText='left:'+Math.random()*100+'vw;width:'+d+'px;height:'+d+'px;animation-duration:'+(14+Math.random()*16)+'s;animation-delay:-'+Math.random()*20+'s';
      document.body.appendChild(s);
    }
  });
})();
