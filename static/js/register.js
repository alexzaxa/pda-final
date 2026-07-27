let registerOrdersState=[],registerPaymentOrdersState=[],registerPaymentOrder=null;
let registerSelection={},registerMethod='cash',registerLastSelectedAmount=0;
const registerStatuses={submitted:'New',accepted:'Accepted',preparing:'Preparing',ready:'Ready',completed:'Collected'};

let registerOrderAlerts=[],registerAlertTimer=null,registerAudioContext=null;
let registerServiceWorkerRegistration=null,registerSystemAlertsReady=false;
let registerAlertsEnabled=localStorage.getItem('register-order-alerts-enabled')!=='false';
let registerAlertVolume=Math.max(0,Math.min(1,Number(localStorage.getItem('register-order-alert-volume')??'0.9')));
let registerAlertRepeat=localStorage.getItem('register-order-alert-repeat')==='true';

function fixedTableOrder(a,b){return Number(a.table_id||a.id)-Number(b.table_id||b.id)}
function seenRegisterNotification(notificationId){try{const seen=JSON.parse(localStorage.getItem('register-seen-order-alerts')||'[]');if(seen.includes(notificationId))return true;seen.push(notificationId);localStorage.setItem('register-seen-order-alerts',JSON.stringify(seen.slice(-200)));return false}catch{return false}}
function ensureRegisterAudio(){if(!registerAudioContext){const AudioContext=window.AudioContext||window.webkitAudioContext;if(!AudioContext)return null;registerAudioContext=new AudioContext()}if(registerAudioContext.state==='suspended')registerAudioContext.resume().catch(()=>{});return registerAudioContext}
function playRegisterOrderSound(force=false){if(!force&&!registerAlertsEnabled)return false;const context=ensureRegisterAudio();if(!context)return false;const start=context.currentTime+.02,level=Math.max(.01,registerAlertVolume)*.30;[0,.16,.32,.70].forEach((offset,index)=>{const oscillator=context.createOscillator(),gain=context.createGain();oscillator.type=index===3?'square':'sine';oscillator.frequency.setValueAtTime([880,1175,1480,990][index],start+offset);gain.gain.setValueAtTime(.0001,start+offset);gain.gain.exponentialRampToValueAtTime(level,start+offset+.018);gain.gain.exponentialRampToValueAtTime(.0001,start+offset+.13);oscillator.connect(gain);gain.connect(context.destination);oscillator.start(start+offset);oscillator.stop(start+offset+.15)});return true}
async function prepareRegisterSystemAlerts(requestPermission=false){
  if(!('serviceWorker' in navigator)||!('Notification' in window))return false;
  try{
    registerServiceWorkerRegistration=registerServiceWorkerRegistration||await navigator.serviceWorker.register('/register-sw.js',{scope:'/'});
    if(requestPermission&&Notification.permission==='default')await Notification.requestPermission();
    registerSystemAlertsReady=Notification.permission==='granted';updateRegisterAlertControls();return registerSystemAlertsReady;
  }catch{return false}
}
async function showRegisterSystemNotification(alert){
  if(document.visibilityState==='visible'||!await prepareRegisterSystemAlerts(false))return;
  const itemCount=Number(alert.new_item_count)||0,body=`${alert.waiter_name} · ${itemCount} new item${itemCount===1?'':'s'} · ${new Date(alert.order_time).toLocaleTimeString('el-GR',{hour:'2-digit',minute:'2-digit'})}`;
  try{await registerServiceWorkerRegistration.showNotification(`New order · ${alert.table_name}`,{body,tag:alert.notification_id,renotify:true,requireInteraction:true,silent:false,vibrate:[300,120,300,120,600],data:{url:'/register'}})}catch{try{new Notification(`New order · ${alert.table_name}`,{body,tag:alert.notification_id,silent:false})}catch{}}
}
function updateRegisterAlertControls(){const status=document.getElementById('registerAlertStatus'),toggle=document.getElementById('registerAlertToggle'),volume=document.getElementById('registerAlertVolume'),repeat=document.getElementById('registerAlertRepeat'),background=registerSystemAlertsReady?' · background notifications on':('Notification' in window&&Notification.permission==='denied'?' · notifications blocked':'');if(status)status.textContent=registerAlertsEnabled?`Sound enabled · ${Math.round(registerAlertVolume*100)}%${background}`:'Sound disabled';if(toggle)toggle.textContent=registerAlertsEnabled?'Disable sound':'Enable sound';if(volume)volume.value=String(Math.round(registerAlertVolume*100));if(repeat)repeat.checked=registerAlertRepeat}
async function toggleRegisterAlerts(){registerAlertsEnabled=!registerAlertsEnabled;localStorage.setItem('register-order-alerts-enabled',String(registerAlertsEnabled));if(registerAlertsEnabled){ensureRegisterAudio();await prepareRegisterSystemAlerts(true);playRegisterOrderSound(true)}else stopRegisterAlertRepeat();updateRegisterAlertControls()}
async function testRegisterAlertSound(){ensureRegisterAudio();const notificationsReady=await prepareRegisterSystemAlerts(true);playRegisterOrderSound(true);if(notificationsReady)try{await registerServiceWorkerRegistration.showNotification('Register alert test',{body:'Background order notifications are enabled.',tag:'register-alert-test',renotify:true,silent:false,vibrate:[300,120,600],data:{url:'/register'}})}catch{}toast(notificationsReady?'Sound and background notifications are ready':('Notification' in window&&Notification.permission==='denied'?'Sound works, but notifications are blocked in phone settings':'Order alert sound test'))}
function setRegisterAlertVolume(value){registerAlertVolume=Math.max(0,Math.min(1,Number(value)/100));localStorage.setItem('register-order-alert-volume',String(registerAlertVolume));updateRegisterAlertControls()}
function setRegisterAlertRepeat(enabled){registerAlertRepeat=Boolean(enabled);localStorage.setItem('register-order-alert-repeat',String(registerAlertRepeat));if(registerAlertRepeat&&registerOrderAlerts.length)startRegisterAlertRepeat();else stopRegisterAlertRepeat()}
function stopRegisterAlertRepeat(){if(registerAlertTimer){clearInterval(registerAlertTimer);registerAlertTimer=null}}
function startRegisterAlertRepeat(){stopRegisterAlertRepeat();if(!registerAlertRepeat||!registerAlertsEnabled||!registerOrderAlerts.length)return;registerAlertTimer=setInterval(()=>{if(registerOrderAlerts.length)playRegisterOrderSound()},12000)}
function renderRegisterOrderAlerts(){const dock=document.getElementById('registerOrderAlert'),items=document.getElementById('registerOrderAlertItems'),count=document.getElementById('registerOrderAlertCount');if(!dock||!items)return;dock.hidden=!registerOrderAlerts.length;if(count)count.textContent=registerOrderAlerts.length===1?'1 παραγγελία χωρίς επιβεβαίωση':`${registerOrderAlerts.length} παραγγελίες χωρίς επιβεβαίωση`;items.innerHTML=registerOrderAlerts.map(alert=>`<article><div><strong>${esc(alert.table_name)}</strong><span>${esc(alert.waiter_name)} · ${new Date(alert.order_time).toLocaleTimeString('el-GR',{hour:'2-digit',minute:'2-digit'})}</span><b>${alert.new_item_count} νέα τεμάχια</b></div><button onclick="acknowledgeRegisterOrder('${encodeURIComponent(alert.notification_id)}')">Επιβεβαίωση</button></article>`).join('')}
async function acknowledgeRegisterOrder(encodedNotificationId){const notificationId=decodeURIComponent(encodedNotificationId);try{await api(`/api/register/notifications/${encodeURIComponent(notificationId)}/acknowledge`,{method:'POST'});removeRegisterAlert(notificationId);toast('Η παραγγελία επιβεβαιώθηκε')}catch(error){toast(error.message,true)}}
function removeRegisterAlert(notificationId){registerOrderAlerts=registerOrderAlerts.filter(alert=>alert.notification_id!==notificationId);renderRegisterOrderAlerts();renderRegisterOrders();if(!registerOrderAlerts.length)stopRegisterAlertRepeat()}
async function refreshRegisterNotifications(){try{registerOrderAlerts=await api('/api/register/notifications');registerOrderAlerts.forEach(alert=>seenRegisterNotification(alert.notification_id));renderRegisterOrderAlerts();renderRegisterOrders();if(registerOrderAlerts.length)startRegisterAlertRepeat()}catch(error){toast(error.message,true)}}
async function handleRegisterOrderNotification(event){if(event.event==='register_notification_acknowledged'){removeRegisterAlert(event.data?.notification_id);return}if(event.event!=='order_submitted'||!event.data?.notification_id)return;if(seenRegisterNotification(event.data.notification_id))return;registerOrderAlerts.unshift(event.data);renderRegisterOrderAlerts();renderRegisterOrders();playRegisterOrderSound();showRegisterSystemNotification(event.data);try{navigator.vibrate?.([250,100,250,100,450])}catch{}startRegisterAlertRepeat()}

async function refreshRegister(){
  try{registerOrdersState=await api('/api/register/orders');renderRegisterOrders()}catch(error){toast(error.message,true)}
}

function renderRegisterOrders(){
  const items=registerOrdersState.flatMap(order=>order.items.filter(item=>!['draft','cancelled','completed'].includes(item.status)));
  registerSummary.innerHTML=`<div class="stat"><span>Open orders</span><strong>${registerOrdersState.length}</strong></div><div class="stat"><span>New items</span><strong>${items.filter(item=>item.status==='submitted').length}</strong></div><div class="stat"><span>Preparing</span><strong>${items.filter(item=>['accepted','preparing'].includes(item.status)).length}</strong></div><div class="stat"><span>Ready</span><strong>${items.filter(item=>item.status==='ready').length}</strong></div>`;
  if(window.orderTabBadge)orderTabBadge.textContent=String(items.filter(item=>item.status==='submitted').length);
  const sortedOrders=[...registerOrdersState].sort(fixedTableOrder);
  registerOrders.innerHTML=sortedOrders.map(order=>{
    const visible=order.items.filter(item=>!['draft','cancelled','completed'].includes(item.status));
    if(!visible.length)return '';
    const canStartAll=visible.some(item=>['submitted','accepted'].includes(item.status));
    const submittedTimes=visible.map(item=>Date.parse(item.submitted_at)).filter(Number.isFinite),oldest=submittedTimes.length?Math.min(...submittedTimes):Date.now(),age=Math.max(0,Math.floor((Date.now()-oldest)/60000)),urgency=age>=10?'urgent':age>=5?'warning':'fresh';
    return `<article class="register-order-card ${urgency}"><header><div><span class="eyebrow">ORDER #${order.id}</span><h2>${esc(order.table_name)}</h2><small>${esc(order.waiter_name)} · <strong class="order-wait-time">${age} λεπτά</strong></small></div><div class="register-order-header-actions"><strong>${visible.length} γραμμές</strong><b>${euro(order.totals.total_cents)}</b>${canStartAll?`<button class="start-all-order" onclick="startAllRegisterOrder(${order.id},${order.version})">▶ Έναρξη όλων</button>`:''}</div></header><div class="register-item-list">${visible.map(item=>`<div class="register-item ${item.status}"><div><span class="status-pill ${item.status}">${esc(registerStatuses[item.status]||item.status)}</span><span class="payment-state ${order.totals.total_cents===0?'paid':item.payment_state}">${order.totals.total_cents===0?'Δωρεάν · 0,00 €':item.payment_state==='paid'?'Πληρωμένο':item.payment_state==='partial'?`Μερικώς πληρωμένο ${item.paid_quantity}/${item.quantity}`:'Απλήρωτο'}</span><h3>${item.quantity} × ${esc(item.product_name)}</h3>${item.modifiers.length?`<p>${item.modifiers.map(modifier=>esc(modifier.option_name)).join(', ')}</p>`:''}${item.notes?`<p class="note">${esc(item.notes)}</p>`:''}</div><div class="register-item-actions">${['submitted','accepted'].includes(item.status)?`<button onclick="setRegisterStatus(${item.id},'preparing',${item.version})">Έναρξη</button>`:''}${item.status==='preparing'?`<button class="ready-action" onclick="setRegisterStatus(${item.id},'ready',${item.version})">Έτοιμο</button>`:''}${item.status==='ready'?`<button class="collected-action" onclick="setRegisterStatus(${item.id},'completed',${item.version})">Παραλήφθηκε</button>`:''}</div></div>`).join('')}</div></article>`;
  }).join('')||'<div class="panel empty"><h2>No active orders</h2><p>New submitted orders will appear here automatically.</p></div>';
  const visibleOrders=sortedOrders.filter(order=>order.items.some(item=>!['draft','cancelled','completed'].includes(item.status))),alertedOrders=new Set(registerOrderAlerts.map(alert=>Number(alert.order_id)));
  registerOrders.querySelectorAll('.register-order-card').forEach((card,index)=>card.classList.toggle('new-order-highlight',alertedOrders.has(Number(visibleOrders[index]?.id))));
}

async function setRegisterStatus(itemId,status,version){
  try{await api(`/api/order-items/${itemId}/status`,{method:'POST',body:JSON.stringify({status,expected_version:version,request_id:uid(),reason:''})});await refreshRegister();toast(status==='ready'?'The waiter was notified':'Order updated')}catch(error){toast(error.message,true);await refreshRegister()}
}

async function startAllRegisterOrder(orderId,version){
  try{const result=await api(`/api/register/orders/${orderId}/start-all`,{method:'POST',body:JSON.stringify({request_id:uid(),expected_version:version})});toast(`${result.started_items} item${result.started_items===1?'':'s'} started`);await refreshRegister()}catch(error){toast(error.message,true);await refreshRegister()}
}

async function showRegisterPayments(){barOrdersView.hidden=true;registerPaymentsView.hidden=false;registerOrdersTab?.classList.remove('active');registerPaymentsTab?.classList.add('active');await refreshRegisterPayments()}
function showBarOrders(){registerPaymentsView.hidden=true;barOrdersView.hidden=false;registerPaymentsTab?.classList.remove('active');registerOrdersTab?.classList.add('active');refreshRegister()}

async function refreshRegisterPayments(){
  try{registerPaymentOrdersState=await api('/api/register/payment-orders');renderRegisterPayments()}catch(error){toast(error.message,true)}
}

function renderRegisterPayments(){
  registerPaymentOrdersState=[...registerPaymentOrdersState].sort(fixedTableOrder);
  const remaining=registerPaymentOrdersState.reduce((sum,order)=>sum+order.totals.balance_cents,0);
  const partial=registerPaymentOrdersState.filter(order=>order.payment_status==='partial').length;
  if(window.paymentTabBadge)paymentTabBadge.textContent=String(registerPaymentOrdersState.length);
  const today=new Date().toLocaleDateString('en-CA');
  const paymentsToday=registerPaymentOrdersState.reduce((sum,order)=>sum+order.payments.filter(payment=>!payment.voided&&payment.created_local_date===today).length,0);
  registerPaymentSummary.innerHTML=`<div class="stat"><span>Active tables</span><strong>${registerPaymentOrdersState.length}</strong></div><div class="stat"><span>Partially paid</span><strong>${partial}</strong></div><div class="stat"><span>Remaining</span><strong>${euro(remaining)}</strong></div><div class="stat"><span>Payments today</span><strong>${paymentsToday}</strong></div>`;
  registerPaymentOrders.innerHTML=registerPaymentOrdersState.map(order=>`<article class="register-payment-card"><header><div><span class="eyebrow">ORDER #${order.id}</span><h2>${esc(order.table_name)}</h2><small>${esc(order.waiter_name)}</small></div><div><span>Remaining</span><strong>${euro(order.totals.balance_cents)}</strong></div></header><div class="register-payment-lines">${order.items.filter(item=>item.status!=='cancelled').map(item=>`<div><span class="payment-state ${order.totals.total_cents===0?'paid':item.payment_state}">${order.totals.total_cents===0?'Free':item.payment_state==='paid'?'Paid':item.payment_state==='partial'?`Partial ${item.paid_quantity}/${item.quantity}`:'Unpaid'}</span><strong>${item.quantity} × ${esc(item.product_name)}</strong><b>${euro(item.unit_price_cents*item.quantity)}</b></div>`).join('')}</div><footer>${order.totals.total_cents===0?'<button disabled>Free · 0,00 €</button>':`<button class="success" onclick="openRegisterPayment(${order.id})">Take payment</button>`}</footer>${order.payments.length?`<div class="register-payment-history"><h3>Payment history</h3>${order.payments.map(payment=>`<div class="${payment.voided?'voided':''}"><span><strong>${euro(payment.amount_cents)} · ${esc(payment.method)}</strong><small>${esc(payment.created_at)} · ${esc(payment.created_by_name||'')}</small></span><button onclick="openPaymentReceipt(${payment.id})">Receipt</button>${payment.voided?'<em>Corrected</em>':`<button class="danger-text" onclick="correctRegisterPayment(${payment.id})">Correct</button>`}</div>`).join('')}</div>`:''}</article>`).join('')||'<div class="panel empty"><h2>No active tables</h2><p>Tables disappear automatically after every item is fully paid.</p></div>';
}

function registerEligibleItems(){return registerPaymentOrder.items.filter(item=>!['draft','cancelled'].includes(item.status)&&item.remaining_quantity>0)}
function registerSelectedAmount(){return registerEligibleItems().reduce((total,item)=>total+(item.payable_remaining_unit_amounts||[]).slice(0,registerSelection[item.id]||0).reduce((sum,value)=>sum+value,0),0)}
function openRegisterPayment(orderId){
  registerPaymentOrder=registerPaymentOrdersState.find(order=>order.id===orderId);if(!registerPaymentOrder)return;
  if(registerPaymentOrder.items.some(item=>item.status==='draft'))return toast('The waiter must send all draft items first',true);
  registerSelection={};registerMethod='cash';registerLastSelectedAmount=0;registerTendered.value='0.00';registerTip.value='0';registerPaymentTitle.textContent=`Payment — ${registerPaymentOrder.table_name}`;chooseRegisterMethod('cash',false);renderRegisterPaymentItems();registerPaymentDialog.showModal();
}
function renderRegisterPaymentItems(){
  registerPaymentItems.innerHTML=registerEligibleItems().map(item=>{const selected=registerSelection[item.id]||0;return `<article class="payment-pick ${selected?'selected':''}"><button class="payment-pick-main" onclick="toggleRegisterItem(${item.id})"><span class="payment-check">${selected?'✓':''}</span><span><strong>${esc(item.product_name)}</strong><small>${euro(item.unit_price_cents)} each · ${item.remaining_quantity} unpaid</small></span><b>${euro((item.payable_remaining_unit_amounts||[]).slice(0,selected).reduce((sum,value)=>sum+value,0))}</b></button><div class="payment-qty"><button onclick="changeRegisterQuantity(${item.id},-1)">−</button><strong>${selected}</strong><button onclick="changeRegisterQuantity(${item.id},1)">+</button><button onclick="selectAllRegisterItem(${item.id})">All</button></div></article>`}).join('');
  const selectedAmount=registerSelectedAmount(),tendered=Math.max(0,Math.round(Number(String(registerTendered.value||'0').replace(',','.'))*100)||0);
  if(registerMethod==='cash'&&tendered===registerLastSelectedAmount)registerTendered.value=(selectedAmount/100).toFixed(2);
  registerLastSelectedAmount=selectedAmount;updateRegisterPaymentPreview();
}
function toggleRegisterItem(itemId){const item=registerEligibleItems().find(candidate=>candidate.id===itemId);if(!item)return;registerSelection[itemId]=registerSelection[itemId]?0:1;renderRegisterPaymentItems()}
function changeRegisterQuantity(itemId,change){const item=registerEligibleItems().find(candidate=>candidate.id===itemId);if(!item)return;registerSelection[itemId]=Math.max(0,Math.min(item.remaining_quantity,(registerSelection[itemId]||0)+change));renderRegisterPaymentItems()}
function selectAllRegisterItem(itemId){const item=registerEligibleItems().find(candidate=>candidate.id===itemId);if(!item)return;registerSelection[itemId]=item.remaining_quantity;renderRegisterPaymentItems()}
function chooseRegisterMethod(method,refresh=true){registerMethod=method;registerCashMethod.classList.toggle('active',method==='cash');registerCardMethod.classList.toggle('active',method==='card');registerTenderedLabel.hidden=method!=='cash';if(method==='cash'&&!registerTendered.value)registerTendered.value=(registerSelectedAmount()/100).toFixed(2);if(refresh)updateRegisterPaymentPreview()}
function updateRegisterPaymentPreview(){const amount=registerSelectedAmount(),tendered=Math.max(0,Math.round(Number(String(registerTendered.value||'0').replace(',','.'))*100)||0),cashOk=registerMethod!=='cash'||tendered>=amount;registerPaymentTotal.textContent=euro(amount);registerPaymentPreview.innerHTML=`<p><span>Selected units</span><strong>${Object.values(registerSelection).reduce((sum,value)=>sum+value,0)}</strong></p><p><span>Method</span><strong>${registerMethod==='cash'?'Cash':'Card'}</strong></p>${registerMethod==='cash'?`<p class="${cashOk?'change':'invalid'}"><span>${cashOk?'Change due':'Cash received is too low'}</span><strong>${euro(Math.abs(tendered-amount))}</strong></p>`:''}`;registerConfirmPayment.disabled=amount<=0||!cashOk}
async function confirmRegisterPayment(){
  const items=Object.entries(registerSelection).filter(([,quantity])=>quantity>0).map(([order_item_id,quantity])=>({order_item_id:Number(order_item_id),quantity}));if(!items.length)return toast('Select at least one item',true);
  const tendered=Math.max(0,Math.round(Number(String(registerTendered.value||'0').replace(',','.'))*100)||0);registerConfirmPayment.disabled=true;
  try{const result=await api(`/api/orders/${registerPaymentOrder.id}/item-payments`,{method:'POST',body:JSON.stringify({method:registerMethod,items,amount_tendered_cents:registerMethod==='cash'?tendered:null,tip_cents:Math.max(0,Math.round(Number(registerTip.value||0)*100)||0),request_id:uid(),expected_version:registerPaymentOrder.version})});registerPaymentDialog.close();toast(result.closed?'Payment confirmed — table closed':`Payment confirmed — ${euro(result.amount_cents)}`);await refreshRegisterPayments()}catch(error){toast(error.message,true);registerConfirmPayment.disabled=false;await refreshRegisterPayments()}
}

async function correctRegisterPayment(paymentId){
  const reason=prompt('Reason for correcting this payment');if(!reason||reason.trim().length<3)return;
  const manager_username=prompt('Administrator username');if(manager_username===null)return;
  const manager_password=prompt('Administrator password / PIN');if(manager_password===null)return;
  try{await api(`/api/payments/${paymentId}/void`,{method:'POST',body:JSON.stringify({request_id:uid(),reason:reason.trim(),manager_username,manager_password})});toast('Payment corrected and items returned to unpaid');await refreshRegisterPayments()}catch(error){toast(error.message,true)}
}

connectLive(async event=>{await handleRegisterOrderNotification(event);if(event.event!=='connected'){await refreshRegister();if(!registerPaymentsView.hidden)await refreshRegisterPayments()}});
window.addEventListener('pda-network-state',event=>{registerOfflineBanner.hidden=event.detail.online;document.body.classList.toggle('register-is-offline',!event.detail.online)});
document.addEventListener('pointerdown',()=>ensureRegisterAudio(),{once:true});
updateRegisterAlertControls();prepareRegisterSystemAlerts(false);renderRegisterOrderAlerts();refreshRegister();refreshRegisterNotifications();setInterval(()=>{if(document.visibilityState==='visible')renderRegisterOrders()},30000);
