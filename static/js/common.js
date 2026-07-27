const euro=c=>(Number(c||0)/100).toLocaleString('el-GR',{style:'currency',currency:'EUR'});
const uid=()=>crypto.randomUUID?crypto.randomUUID():`${Date.now()}-${Math.random()}`;
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#039;'}[c]));
async function api(url,options={}){let r;const {headers={},...fetchOptions}=options;try{r=await fetch(url,{...fetchOptions,headers:{'Content-Type':'application/json',...headers}})}catch(cause){const error=new Error('No connection to the restaurant server');error.offline=true;error.cause=cause;throw error}if(r.status===401){location.href='/login';const error=new Error('Authentication required');error.status=401;throw error}if(!r.ok){let d={};try{d=await r.json()}catch{}const error=new Error(d.detail||`Request failed (${r.status})`);error.status=r.status;error.details=d;throw error}return r.status===204?null:r.json()}
function toast(message,error=false){const t=document.getElementById('toast');if(!t){alert(message);return}t.textContent=message;t.className=`toast show ${error?'error':''}`;clearTimeout(window._toast);window._toast=setTimeout(()=>t.className='toast',2600)}
async function logout(){try{await api('/api/auth/logout',{method:'POST'})}finally{location.href='/login'}}
function connectLive(onEvent){let ws,retry=1000,stopped=false,retryTimer;const badge=document.getElementById('networkBadge');const setState=online=>{window.dispatchEvent(new CustomEvent('pda-network-state',{detail:{online}}));if(badge){badge.className=`network ${online?'online':'offline'}`;badge.textContent=online?'● Live':'● Reconnecting'}};const open=()=>{if(stopped)return;const scheme=location.protocol==='https:'?'wss':'ws';ws=new WebSocket(`${scheme}://${location.host}/ws`);ws.onopen=()=>{retry=1000;setState(true)};ws.onmessage=e=>{if(e.data==='pong')return;try{onEvent(JSON.parse(e.data))}catch{}};ws.onclose=()=>{setState(false);if(!stopped){retryTimer=setTimeout(open,retry);retry=Math.min(retry*1.7,12000)}};ws.onerror=()=>ws.close()};open();const heartbeat=setInterval(()=>{if(ws?.readyState===1)ws.send('ping')},20000);return()=>{stopped=true;clearTimeout(retryTimer);clearInterval(heartbeat);ws?.close()}}

function openReceipt(orderId,autoPrint=true){
  const url=`/receipt/${encodeURIComponent(orderId)}${autoPrint?'?print=1':''}`;
  const receiptWindow=window.open(url,'_blank');
  if(receiptWindow) receiptWindow.opener=null;
  if(!receiptWindow) toast('Το πρόγραμμα περιήγησης μπλόκαρε την απόδειξη. Επιτρέψτε τα αναδυόμενα παράθυρα.',true);
}

function openPaymentReceipt(paymentId,autoPrint=true){
  const url=`/payment-receipt/${encodeURIComponent(paymentId)}${autoPrint?'?print=1':''}`;
  const receiptWindow=window.open(url,'_blank');
  if(receiptWindow) receiptWindow.opener=null;
  if(!receiptWindow) location.href=url;
}


async function changeOwnPassword(){
  const current=prompt('Τρέχων κωδικός / PIN');
  if(current===null)return;
  const next=prompt(CURRENT_USER?.role==='admin'?'Νέος κωδικός (τουλάχιστον 10 χαρακτήρες με γράμματα και αριθμούς)':'Νέος κωδικός / PIN (τουλάχιστον 4 χαρακτήρες)');
  if(!next)return;
  const confirmNext=prompt('Επανάλαβε τον νέο κωδικό');
  if(next!==confirmNext){toast('Οι νέοι κωδικοί δεν ταιριάζουν.',true);return}
  try{
    await api('/api/auth/change-password',{method:'POST',body:JSON.stringify({current_password:current,new_password:next})});
    toast('Ο κωδικός άλλαξε με επιτυχία.');
  }catch(error){toast(error.message,true)}
}

(function setupSecureSession(){
  if(!window.CURRENT_USER)return;
  const idleMinutes=Number(window.SESSION_IDLE_MINUTES||30);
  const idleLimit=idleMinutes*60*1000;
  let lastActivity=Date.now();
  let lastHeartbeat=0;
  let warned=false;
  const markActivity=()=>{
    lastActivity=Date.now();warned=false;
    if(Date.now()-lastHeartbeat>4*60*1000){
      lastHeartbeat=Date.now();
      fetch('/api/auth/heartbeat',{method:'POST',headers:{'Content-Type':'application/json'}}).then(r=>{if(r.status===401)location.href='/login'}).catch(()=>{});
    }
  };
  ['pointerdown','keydown','touchstart','scroll'].forEach(name=>addEventListener(name,markActivity,{passive:true}));
  setInterval(async()=>{
    const elapsed=Date.now()-lastActivity;
    if(elapsed>=idleLimit){
      try{await fetch('/api/auth/logout',{method:'POST'})}catch{}
      location.href='/login?reason=idle';
      return;
    }
    if(!warned&&elapsed>=Math.max(0,idleLimit-2*60*1000)){
      warned=true;toast(`Αυτόματη αποσύνδεση σε 2 λεπτά λόγω αδράνειας.`,true);
    }
  },30000);
})();
