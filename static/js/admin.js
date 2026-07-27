let adminState = null;
let currentAdminOrder = null;
let adminProductsCache = [];
let manosRemovalSelection = new Map();
let manosDeletionState = {waiters:[],removals:[]};
const isManosAccount = String(window.CURRENT_USER?.username || "").toLowerCase() === "manos";

const statusLabels = {
  available: "Ελεύθερο",
  occupied: "Ανοιχτό",
  order_pending: "Νέα παραγγελία",
  preparing: "Ετοιμάζεται",
  ready: "Έτοιμο",
  waiting_payment: "Πληρωμή",
  closed: "Κλειστό",
};

document.querySelectorAll("[data-admin-view]").forEach((button) => {
  button.addEventListener("click", () => {
    document.querySelectorAll("[data-admin-view]").forEach((item) => item.classList.toggle("active", item === button));
    document.querySelectorAll(".admin-section").forEach((section) => section.classList.toggle("active", section.id === button.dataset.adminView));
    if (button.dataset.adminView === "printer") loadPrinterSettings();
    if (button.dataset.adminView === "reports" && isManosAccount) loadManosDeletionReport();
  });
});

async function loadPrinterSettings(){
  const select=document.getElementById('adminPrinterSelect'),status=document.getElementById('adminPrinterStatus');if(!select)return;
  select.disabled=true;status.textContent='Reading printers installed in Windows…';
  try{
    const result=await api('/api/admin/printers');
    select.innerHTML=`<option value="">Do not print automatically</option>${result.printers.map(printer=>`<option value="${esc(printer.name)}" ${printer.supports_raw===false?'disabled':''}>${esc(printer.name)}${printer.default?' — Windows default':''}${printer.supports_raw===false?' — PDF preview only':''}</option>`).join('')}`;
    select.value=result.selected||'';select.disabled=false;
    status.textContent=result.printers.length?`${result.printers.length} printer${result.printers.length===1?'':'s'} found. Current: ${result.selected||'automatic printing disabled'}.`:'No Windows printers were found. Install the printer in Windows first, then refresh.';
  }catch(error){status.textContent=error.message;toast(error.message,true)}
}

async function saveAdminPrinter(){
  const printer_name=adminPrinterSelect.value;
  try{await api('/api/admin/printer',{method:'POST',body:JSON.stringify({printer_name})});adminPrinterStatus.textContent=printer_name?`Saved: ${printer_name}. New order tickets will print automatically.`:'Automatic order-ticket printing disabled.';toast(printer_name?'Printer saved':'Automatic printing disabled')}catch(error){toast(error.message,true)}
}

async function testAdminPrinter(){
  try{const result=await api('/api/admin/printer/test',{method:'POST'});toast(`Test ticket sent to ${result.printer}`)}catch(error){toast(error.message,true)}
}

async function downloadPdfPrinterTest(){
  try{
    const response=await fetch('/api/admin/printer/test-pdf',{method:'POST'});
    if(response.status===401){location.href='/login';return}
    if(!response.ok){let detail='PDF test failed';try{detail=(await response.json()).detail||detail}catch{}throw new Error(detail)}
    const url=URL.createObjectURL(await response.blob()),link=document.createElement('a');
    link.href=url;link.download='pda-printer-test.pdf';document.body.appendChild(link);link.click();link.remove();
    setTimeout(()=>URL.revokeObjectURL(url),1000);toast('Valid PDF test downloaded');
  }catch(error){toast(error.message,true)}
}

async function refreshAdmin() {
  try {
    adminState = await api("/api/admin/overview");
    adminState.tables=[...adminState.tables].sort((a,b)=>Number(a.id)-Number(b.id));
    renderAdmin();
    const lastUpdate = document.getElementById("lastUpdateText");
    if (lastUpdate) lastUpdate.textContent = `Τελευταία ενημέρωση ${new Date().toLocaleTimeString("el-GR", {hour: "2-digit", minute: "2-digit", second: "2-digit"})}`;
  } catch (error) {
    toast(error.message, true);
  }
}

function renderAdmin() {
  const activeTables = adminState.tables.filter((table) => table.current_order_id);
  const pendingItems = adminState.active_orders.reduce(
    (count, order) => count + order.items.filter((item) => item.status === "submitted").length,
    0,
  );

  adminStats.innerHTML = `
    <div class="stat"><span>Ανοιχτά τραπέζια</span><strong>${activeTables.length}</strong></div>
    <div class="stat"><span>Νέα items</span><strong>${pendingItems}</strong></div>
    <div class="stat"><span>Σήμερα</span><strong>${euro(adminState.report.sales_cents)}</strong></div>
    <div class="stat"><span>Αυτή την εβδομάδα</span><strong>${euro(adminState.report.week_sales_cents)}</strong></div>
    <div class="stat"><span>Αποδείξεις</span><strong>${adminState.report.order_count}</strong></div>`;

  adminTableGrid.innerHTML = adminState.tables.map((table) => `
    <button class="table-card ${table.status}" onclick="adminSelectTable(${table.id})">
      <span class="table-status">${statusLabels[table.status]}</span>
      <strong>${esc(table.name)}</strong>
      <small>${table.current_order_id ? `${esc(table.waiter_name)} · #${table.current_order_id}` : "Κενό"}</small>
      ${table.totals ? `<b>${euro(table.totals.total_cents)}</b>` : ""}
      ${table.new_items ? `<em>${table.new_items} νέα</em>` : ""}
    </button>`).join("");

  renderOrders();
  renderMenuAdmin();
  renderStaff();
  renderReports();
  renderHistory();
  renderMaintenance();
}

function renderOrders() {
  if (!adminState.active_orders.length) {
    orderQueue.innerHTML = '<div class="panel empty">Δεν υπάρχουν ενεργές παραγγελίες.</div>';
    return;
  }

  const nextStatuses={submitted:["accepted","preparing","cancelled"],accepted:["preparing","cancelled"],preparing:["ready","cancelled"],ready:["completed","cancelled"],completed:[],cancelled:[]};
  orderQueue.innerHTML = adminState.active_orders.map((order) => `
    <article class="queue-card">
      <header>
        <div><span class="status-pill">${esc(order.table_name)}</span><h2>#${order.id} · ${esc(order.waiter_name)}</h2></div>
        <strong>${euro(order.totals.total_cents)}</strong>
      </header>
      <div class="kitchen-items">
        ${order.items.filter((item) => !["cancelled", "draft"].includes(item.status)).map((item) => `
          <div class="kitchen-item ${item.status}">
            <div><span>${item.quantity}×</span> <strong>${esc(item.product_name)}</strong>${item.notes ? `<small>“${esc(item.notes)}”</small>` : ""}</div>
            <div class="status-actions">
              ${(nextStatuses[item.status]||[]).map((status) => `
                <button onclick="setItemStatus(${item.id}, '${status}', ${item.version})">${status}</button>`).join("")}
              <button onclick="adminEditItem(${item.id})">edit</button>
            </div>
          </div>`).join("")}
      </div>
      <button class="ghost full" onclick="openAdminOrder(${order.id})">Πλήρης παραγγελία</button>
    </article>`).join("");
}

async function setItemStatus(itemId, status, version) {
  const reason = status === "cancelled" ? prompt("Cancellation reason") : "";
  if (status === "cancelled" && (!reason || reason.trim().length < 3)) return;
  try {
    await api(`/api/order-items/${itemId}/status`, {
      method: "POST",
      body: JSON.stringify({ status, expected_version: version, request_id: uid(), reason: reason || "" }),
    });
    await refreshAdmin();
    if (currentAdminOrder) await openAdminOrder(currentAdminOrder.id);
  } catch (error) {
    toast(error.message, true);
    await refreshAdmin();
  }
}

function adminSelectTable(tableId) {
  const table = adminState.tables.find((entry) => entry.id === tableId);
  if (table.current_order_id) {
    openAdminOrder(table.current_order_id);
    return;
  }

  adminFormBody.innerHTML = `
    <h2>${esc(table.name)}</h2>
    <label>Άτομα<input id="adminGuests" type="number" min="1" value="2"></label>
    <button class="primary xl" onclick="adminOpenTable(${table.id}, ${table.version})">Άνοιγμα τραπεζιού</button>
    ${table.status === "closed" && table.last_order_id ? `<button class="ghost xl" onclick="adminReopen(${table.id})">Επαναφορά τελευταίας</button>` : ""}`;
  adminFormDialog.showModal();
}

async function adminOpenTable(tableId, version) {
  try {
    const result = await api(`/api/tables/${tableId}/open`, {
      method: "POST",
      body: JSON.stringify({ guest_count: Number(adminGuests.value), request_id: uid(), expected_version: version }),
    });
    adminFormDialog.close();
    await refreshAdmin();
    await openAdminOrder(result.order_id);
  } catch (error) {
    toast(error.message, true);
  }
}

async function adminReopen(tableId) {
  const table = adminState.tables.find((entry) => entry.id === tableId);
  const reason = prompt("Reason for reopening this paid bill");
  if (!reason || reason.trim().length < 3) return;
  try {
    await api(`/api/tables/${tableId}/reopen`, { method: "POST", body: JSON.stringify({request_id:uid(),expected_version:table.version,reason}) });
    adminFormDialog.close();
    await refreshAdmin();
  } catch (error) {
    toast(error.message, true);
  }
}

async function openAdminOrder(orderId) {
  try {
    const changingOrder = Number(currentAdminOrder?.id) !== Number(orderId);
    currentAdminOrder = await api(`/api/orders/${orderId}`);
    if (changingOrder) manosRemovalSelection.clear();
    renderAdminOrder();
    adminOrderDialog.showModal();
  } catch (error) {
    toast(error.message, true);
  }
}

function renderAdminOrder() {
  const order = currentAdminOrder;
  const table = adminState.tables.find((entry) => entry.id === order.table_id);
  const activeItems = order.items.filter((item) => item.status !== "cancelled");
  const removableItems = activeItems.filter((item) => !item.paid_quantity);
  const removableIds = new Set(removableItems.map((item) => Number(item.id)));
  for (const itemId of [...manosRemovalSelection.keys()]) if (!removableIds.has(Number(itemId))) manosRemovalSelection.delete(itemId);
  const selectedItems = removableItems.filter((item) => manosRemovalSelection.has(Number(item.id)));
  const selectedRemovalTotal = selectedItems.reduce((total, item) => total + item.unit_price_cents * (manosRemovalSelection.get(Number(item.id))||0), 0);
  const selectedRemovalQuantity=[...manosRemovalSelection.values()].reduce((sum,quantity)=>sum+quantity,0);
  const splits = order.splits.length ? `
    <div class="admin-splits">
      ${order.splits.map((split) => `
        <div class="split-admin-row ${split.paid ? "paid" : ""}">
          <span>${esc(split.label)} <strong>${euro(split.amount_cents)}</strong></span>
          ${split.paid ? `<small>${esc(split.payment_method || "paid")}</small>` : `
            <button onclick="adminPaySplit(${split.id}, 'cash')">Cash</button>
            <button onclick="adminPaySplit(${split.id}, 'card')">Card</button>`}
        </div>`).join("")}
    </div>` : "";

  adminOrderDetail.innerHTML = `
    <span class="eyebrow">${esc(order.table_name)}</span>
    <h1>Order #${order.id}</h1>
    <p>${esc(order.waiter_name)} · ${esc(order.opened_at)}</p>
    ${isManosAccount ? `
      <div class="manos-removal-bar">
        <div><strong>MANOS product removal</strong><small>Tap products below to select them. Paid products cannot be removed.</small></div>
        <span>${selectedRemovalQuantity} τεμάχια · ${euro(selectedRemovalTotal)}</span>
        <button class="danger" onclick="removeSelectedManosItems()" ${selectedItems.length ? "" : "disabled"}>Remove selected products</button>
      </div>` : ""}
    <div class="order-items">
      ${activeItems.map((item) => `
        <article class="order-item ${isManosAccount && !item.paid_quantity ? "manos-removal-selectable" : ""} ${manosRemovalSelection.has(Number(item.id)) ? "manos-removal-selected" : ""}"
          ${isManosAccount && !item.paid_quantity ? `onclick="toggleManosRemovalItem(${item.id})"` : ""}>
          <div>
            <span class="status-pill ${item.status}">${item.status}</span>
            <h3>${item.quantity} × ${esc(item.product_name)}</h3>
            ${item.modifiers.length ? `<p>${item.modifiers.map((modifier) => esc(modifier.option_name)).join(", ")}</p>` : ""}
            ${item.notes ? `<p class="note">${esc(item.notes)}</p>` : ""}
            ${isManosAccount ? `<span class="manos-removal-state">${item.paid_quantity ? "Πληρωμένο — δεν αφαιρείται" : manosRemovalSelection.has(Number(item.id)) ? `Αφαίρεση ${manosRemovalSelection.get(Number(item.id))} από ${item.quantity}` : "Πατήστε για επιλογή"}</span>${!item.paid_quantity&&manosRemovalSelection.has(Number(item.id))&&item.quantity>1?`<div class="manos-quantity-controls" onclick="event.stopPropagation()"><button onclick="changeManosRemovalQuantity(${item.id},-1)">−</button><strong>${manosRemovalSelection.get(Number(item.id))}</strong><button onclick="changeManosRemovalQuantity(${item.id},1)">+</button><button onclick="setManosRemovalQuantity(${item.id},${item.quantity})">Όλα</button></div>`:""}` : ""}
          </div>
          <strong>${euro(item.unit_price_cents * item.quantity)}</strong>
          <div class="item-actions"><button onclick="event.stopPropagation();adminEditItem(${item.id})">Edit quantity / notes</button></div>
        </article>`).join("")}
    </div>
    <div class="bill-card">
      <div><span>Subtotal</span><strong>${euro(order.totals.subtotal_cents)}</strong></div>
      <div><span>Discount</span><strong>${euro(order.totals.discount_cents)}</strong></div>
      <div class="grand"><span>Total</span><strong>${euro(order.totals.total_cents)}</strong></div>
      <div><span>Paid</span><strong>${euro(order.totals.paid_cents)}</strong></div>
      <div><span>Balance</span><strong>${euro(order.totals.balance_cents)}</strong></div>
    </div>
    ${splits}
    <div class="admin-order-actions">
      <button onclick="adminAddItem()">+ Product</button>
      <button onclick="adminDiscount()">Discount</button>
      <button onclick="adminSplit()">Split</button>
      <button onclick="adminTransfer(false)">Transfer</button>
      <button onclick="adminTransfer(true)">Merge</button>
      <button onclick="adminRequestBill(${table.id}, ${table.version})">Request bill</button>
      <button class="success" onclick="adminPay(${table.id}, ${table.version})">Pay & close</button>
      <button class="button-link receipt-action" onclick="openReceipt(${order.id})">🧾 Απόδειξη</button>
    </div>`;
}

function adminEditItem(itemId) {
  const item = currentAdminOrder.items.find((entry) => entry.id === itemId);
  if (!item) return;
  adminFormBody.innerHTML = `
    <h2>Edit ${esc(item.product_name)}</h2>
    <label>Quantity<input id="editItemQty" type="number" min="1" max="99" value="${item.quantity}"></label>
    <label>Notes<textarea id="editItemNotes">${esc(item.notes)}</textarea></label>
    <button class="primary xl" onclick="saveAdminItem(${item.id}, ${item.version})">Save changes</button>`;
  adminFormDialog.showModal();
}

async function saveAdminItem(itemId, version) {
  try {
    await api(`/api/order-items/${itemId}`, {
      method: "PATCH",
      body: JSON.stringify({ quantity: Number(editItemQty.value), notes: editItemNotes.value, expected_version: version, request_id: uid() }),
    });
    adminFormDialog.close();
    await refreshAdmin();
    await openAdminOrder(currentAdminOrder.id);
  } catch (error) {
    toast(error.message, true);
  }
}

function flattenAvailableProducts() {
  return adminState.menu.flatMap((category) => category.products
    .filter((product) => product.available)
    .map((product) => ({ ...product, cat: category })));
}

function adminAddItem() {
  adminProductsCache = flattenAvailableProducts();
  adminFormBody.innerHTML = `
    <h2>Προσθήκη προϊόντος</h2>
    <label>Προϊόν<select id="adminProduct" onchange="renderAdminProductModifiers()">
      ${adminProductsCache.map((product) => `<option value="${product.id}">${esc(product.cat.name)} — ${esc(product.name)} — ${euro(product.price_cents)}</option>`).join("")}
    </select></label>
    <div id="adminModifierFields"></div>
    <label>Ποσότητα<input id="adminQty" type="number" min="1" value="1"></label>
    <label>Σημείωση<textarea id="adminNotes"></textarea></label>
    <button class="primary xl" onclick="doAdminAdd()">Προσθήκη</button>`;
  adminFormDialog.showModal();
  renderAdminProductModifiers();
}

function renderAdminProductModifiers() {
  const product = adminProductsCache.find((entry) => entry.id === Number(adminProduct.value));
  adminModifierFields.innerHTML = (product?.modifier_groups || []).map((group) => `
    <fieldset data-required="${group.required}" data-min="${group.min_select}">
      <legend>${esc(group.name)} ${group.required ? "*" : ""}</legend>
      ${group.options.filter((option) => option.available).map((option) => `
        <label class="option-row">
          <input type="${group.max_select === 1 ? "radio" : "checkbox"}" name="admin-group-${group.id}" value="${option.id}">
          <span>${esc(option.name)}</span><strong>${option.price_cents ? `+${euro(option.price_cents)}` : ""}</strong>
        </label>`).join("")}
    </fieldset>`).join("");
}

async function doAdminAdd() {
  const modifierIds = [...adminModifierFields.querySelectorAll("input:checked")].map((input) => Number(input.value));
  for (const group of adminModifierFields.querySelectorAll("fieldset")) {
    if (Number(group.dataset.required) && group.querySelectorAll("input:checked").length < Number(group.dataset.min)) {
      toast(`Επίλεξε ${group.querySelector("legend").textContent}`, true);
      return;
    }
  }
  try {
    await api(`/api/orders/${currentAdminOrder.id}/items`, {
      method: "POST",
      body: JSON.stringify({
        product_id: Number(adminProduct.value),
        quantity: Number(adminQty.value),
        notes: adminNotes.value,
        modifier_option_ids: modifierIds,
        client_token: uid(),
      }),
    });
    adminFormDialog.close();
    await refreshAdmin();
    await openAdminOrder(currentAdminOrder.id);
  } catch (error) {
    toast(error.message, true);
  }
}

async function adminDiscount() {
  const amount = prompt("Έκπτωση σε ευρώ", "0");
  if (amount === null) return;
  const reason = prompt("Reason for discount");
  if (!reason || reason.trim().length < 3) return;
  try {
    await api(`/api/orders/${currentAdminOrder.id}/discount`, {
      method: "POST",
      body: JSON.stringify({ discount_cents: Math.round(Number(amount.replace(",", ".")) * 100), expected_version: currentAdminOrder.version, request_id: uid(), reason }),
    });
    await refreshAdmin();
    await openAdminOrder(currentAdminOrder.id);
  } catch (error) {
    toast(error.message, true);
  }
}

async function adminSplit() {
  const parts = Number(prompt("Ίσα μέρη", "2"));
  if (!parts) return;
  try {
    await api(`/api/orders/${currentAdminOrder.id}/split`, {
      method: "POST",
      body: JSON.stringify({ mode: "equal", parts, groups: [], expected_version: currentAdminOrder.version, request_id: uid() }),
    });
    await openAdminOrder(currentAdminOrder.id);
    toast("Split created");
  } catch (error) {
    toast(error.message, true);
  }
}

async function adminPaySplit(splitId, method) {
  try {
    const result = await api(`/api/orders/${currentAdminOrder.id}/splits/${splitId}/pay`, {
      method: "POST",
      body: JSON.stringify({ method, request_id: uid(), expected_version: currentAdminOrder.version }),
    });
    toast("Split paid");
    if (result.closed) {
      adminOrderDialog.close();
      currentAdminOrder = null;
      await refreshAdmin();
    } else {
      await refreshAdmin();
      await openAdminOrder(currentAdminOrder.id);
    }
  } catch (error) {
    toast(error.message, true);
  }
}

function adminTransfer(merge) {
  const table = adminState.tables.find((entry) => entry.id === currentAdminOrder.table_id);
  const eligible = adminState.tables.filter((entry) => entry.id !== table.id && (merge ? entry.current_order_id : !entry.current_order_id));
  adminFormBody.innerHTML = `
    <h2>${merge ? "Merge tables" : "Transfer table"}</h2>
    <label>Target table<select id="adminTargetTable">${eligible.map((entry) => `<option value="${entry.id}">${esc(entry.name)} — ${statusLabels[entry.status]}</option>`).join("")}</select></label>
    <button class="primary xl" onclick="doAdminTransfer(${merge})">Confirm</button>`;
  adminFormDialog.showModal();
}

async function doAdminTransfer(merge) {
  const table = adminState.tables.find((entry) => entry.id === currentAdminOrder.table_id);
  try {
    await api(`/api/tables/${table.id}/${merge ? "merge" : "move"}`, {
      method: "POST",
      body: JSON.stringify({ target_table_id: Number(adminTargetTable.value), expected_version: table.version, request_id: uid() }),
    });
    adminFormDialog.close();
    adminOrderDialog.close();
    currentAdminOrder = null;
    await refreshAdmin();
  } catch (error) {
    toast(error.message, true);
  }
}

async function adminRequestBill(tableId, version) {
  try {
    await api(`/api/tables/${tableId}/request-bill`, {
      method: "POST",
      body: JSON.stringify({ expected_version: version, request_id: uid() }),
    });
    adminOrderDialog.close();
    await refreshAdmin();
  } catch (error) {
    toast(error.message, true);
  }
}

async function adminPay(tableId, version) {
  const method = prompt("cash / card", "cash");
  if (!method || !["cash","card"].includes(method)) return;
  try {
    await api(`/api/tables/${tableId}/pay-close`, {
      method: "POST",
      body: JSON.stringify({ method, expected_version: version, request_id: uid() }),
    });
    adminOrderDialog.close();
    currentAdminOrder = null;
    await refreshAdmin();
  } catch (error) {
    toast(error.message, true);
  }
}

function toggleManosRemovalItem(itemId){
  if(!isManosAccount)return;
  const item=currentAdminOrder?.items.find(entry=>Number(entry.id)===Number(itemId));
  if(!item||item.status==='cancelled')return;
  if(item.paid_quantity){toast('Correct the payment before removing this product',true);return}
  const numericId=Number(itemId);
  if(manosRemovalSelection.has(numericId))manosRemovalSelection.delete(numericId);else manosRemovalSelection.set(numericId,1);
  renderAdminOrder();
}
function setManosRemovalQuantity(itemId,quantity){const item=currentAdminOrder?.items.find(entry=>Number(entry.id)===Number(itemId));if(!item||item.paid_quantity)return;const value=Math.max(0,Math.min(Number(item.quantity),Number(quantity)||0));if(value)manosRemovalSelection.set(Number(itemId),value);else manosRemovalSelection.delete(Number(itemId));renderAdminOrder()}
function changeManosRemovalQuantity(itemId,change){setManosRemovalQuantity(itemId,(manosRemovalSelection.get(Number(itemId))||0)+change)}

async function removeSelectedManosItems(){
  if(!isManosAccount||!currentAdminOrder||!manosRemovalSelection.size)return;
  const items=[...manosRemovalSelection.entries()].map(([item_id,quantity])=>({item_id,quantity}));
  const selected=currentAdminOrder.items.filter(item=>manosRemovalSelection.has(Number(item.id)));
  const summary=selected.map(item=>`${manosRemovalSelection.get(Number(item.id))} × ${item.product_name}`).join('\n');
  const reason=prompt('Reason for removing the selected products:','Customer cancellation');
  if(reason===null)return;
  if(reason.trim().length<3){toast('Enter a reason of at least 3 characters',true);return}
  if(!confirm(`Remove these products from ${currentAdminOrder.table_name}?\n\n${summary}\n\nThis action will be recorded in the system log.`))return;
  const orderId=currentAdminOrder.id;
  try{
    const result=await api(`/api/manos/orders/${orderId}/remove-items`,{method:'POST',body:JSON.stringify({items,reason:reason.trim(),confirmed:true,expected_version:currentAdminOrder.version,request_id:uid()})});
    manosRemovalSelection.clear();
    await refreshAdmin();
    await openAdminOrder(orderId);
    toast(`${result.removed_quantity} product(s) removed by MANOS`);
  }catch(error){toast(error.message,true);await refreshAdmin();await openAdminOrder(orderId)}
}

function renderMenuAdmin() {
  const query = (adminMenuSearch?.value || "").toLowerCase();
  const products = adminState.menu
    .flatMap((category) => category.products.map((product) => ({ ...product, cat: category })))
    .filter((product) => !query || `${product.name} ${product.cat.name}`.toLowerCase().includes(query));

  menuManagement.innerHTML = products.map((product) => `
    <article class="manage-row">
      <img src="${esc(product.image)}">
      <div><span>${esc(product.cat.section_name)} · ${esc(product.cat.name)}</span><strong>${esc(product.name)}</strong><small>${esc(product.description)}</small></div>
      <label>Τιμή<input type="number" step="0.10" value="${product.price_cents / 100}" onchange="updatePrice(${product.id}, this.value)"></label>
      <div class="row-actions">
        <button onclick="manageModifiers(${product.id})">Options (${product.modifier_groups.length})</button>
        <button class="availability ${product.available ? "on" : "off"}" onclick="toggleProduct(${product.id}, ${!product.available})">${product.available ? "Διαθέσιμο" : "Μη διαθέσιμο"}</button>
      </div>
    </article>`).join("");
}

adminMenuSearch.addEventListener("input", renderMenuAdmin);

async function updatePrice(productId, value) {
  try {
    await api(`/api/admin/products/${productId}`, { method: "PATCH", body: JSON.stringify({ price_cents: Math.round(Number(value) * 100) }) });
    toast("Η τιμή ενημερώθηκε");
    await refreshAdmin();
  } catch (error) {
    toast(error.message, true);
  }
}

async function toggleProduct(productId, available) {
  try {
    await api(`/api/admin/products/${productId}`, { method: "PATCH", body: JSON.stringify({ available }) });
    await refreshAdmin();
  } catch (error) {
    toast(error.message, true);
  }
}

function openNewCategory() {
  adminFormBody.innerHTML = `
    <h2>Νέα κατηγορία</h2>
    <label>Κύρια ενότητα<input id="newSectionName" placeholder="π.χ. Φαγητό"></label>
    <label>Όνομα κατηγορίας<input id="newCategoryName" placeholder="π.χ. Burgers"></label>
    <label>Σειρά ενότητας<input id="newSectionOrder" type="number" value="99"></label>
    <label>Σειρά κατηγορίας<input id="newCategoryOrder" type="number" value="99"></label>
    <button class="primary xl" onclick="createCategory()">Δημιουργία</button>`;
  adminFormDialog.showModal();
}

async function createCategory() {
  try {
    await api("/api/admin/categories", {
      method: "POST",
      body: JSON.stringify({
        section_name: newSectionName.value,
        name: newCategoryName.value,
        slug: "custom",
        image: "/static/assets/menu/coffee.webp",
        section_order: Number(newSectionOrder.value),
        sort_order: Number(newCategoryOrder.value),
      }),
    });
    adminFormDialog.close();
    await refreshAdmin();
  } catch (error) {
    toast(error.message, true);
  }
}

function openNewProduct() {
  adminFormBody.innerHTML = `
    <h2>Νέο προϊόν</h2>
    <label>Κατηγορία<select id="newProductCat">${adminState.menu.map((category) => `<option value="${category.id}">${esc(category.section_name)} — ${esc(category.name)}</option>`).join("")}</select></label>
    <label>Όνομα<input id="newProductName"></label>
    <label>Περιγραφή<textarea id="newProductDesc"></textarea></label>
    <label>Τιμή €<input id="newProductPrice" type="number" step="0.10"></label>
    <button class="primary xl" onclick="createProduct()">Δημιουργία</button>`;
  adminFormDialog.showModal();
}

async function createProduct() {
  try {
    await api("/api/admin/products", {
      method: "POST",
      body: JSON.stringify({
        category_id: Number(newProductCat.value),
        name: newProductName.value,
        description: newProductDesc.value,
        price_cents: Math.round(Number(newProductPrice.value) * 100),
        available: true,
      }),
    });
    adminFormDialog.close();
    await refreshAdmin();
  } catch (error) {
    toast(error.message, true);
  }
}

function findManagedProduct(productId) {
  for (const category of adminState.menu) {
    const product = category.products.find((entry) => entry.id === productId);
    if (product) return product;
  }
  return null;
}

function manageModifiers(productId) {
  const product = findManagedProduct(productId);
  if (!product) return;
  adminFormBody.innerHTML = `
    <h2>Options — ${esc(product.name)}</h2>
    <div class="modifier-admin-list">
      ${product.modifier_groups.map((group) => `
        <article class="modifier-admin-card">
          <header><strong>${esc(group.name)}</strong><button class="danger-text" onclick="deleteModifierGroup(${group.id}, ${product.id})">Delete group</button></header>
          ${group.options.map((option) => `
            <div class="modifier-option-admin">
              <span>${esc(option.name)}</span>
              <input type="number" step="0.10" value="${option.price_cents / 100}" onchange="updateModifierOption(${option.id}, this.value, ${option.available})">
              <button class="availability ${option.available ? "on" : "off"}" onclick="toggleModifierOption(${option.id}, ${!option.available})">${option.available ? "On" : "Off"}</button>
            </div>`).join("")}
        </article>`).join("") || "<p>Δεν υπάρχουν options.</p>"}
    </div>
    <hr>
    <h3>Νέο option group</h3>
    <label>Όνομα<input id="modifierGroupName" placeholder="π.χ. Μέγεθος"></label>
    <label class="check-line"><input id="modifierRequired" type="checkbox"> Υποχρεωτική επιλογή</label>
    <label>Μέγιστες επιλογές<input id="modifierMax" type="number" min="1" value="1"></label>
    <label>Επιλογές — μία ανά γραμμή, μορφή <code>Όνομα|Τιμή</code><textarea id="modifierOptions" placeholder="Κανονικό|0\nΜεγάλο|1.00"></textarea></label>
    <button class="primary xl" onclick="createModifierGroup(${product.id})">Προσθήκη group</button>`;
  adminFormDialog.showModal();
}

async function createModifierGroup(productId) {
  const options = modifierOptions.value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean).map((line) => {
    const [name, price = "0"] = line.split("|");
    return { name: name.trim(), price_cents: Math.round(Number(price.replace(",", ".")) * 100) };
  });
  try {
    await api(`/api/admin/products/${productId}/modifier-groups`, {
      method: "POST",
      body: JSON.stringify({
        name: modifierGroupName.value,
        required: modifierRequired.checked,
        min_select: modifierRequired.checked ? 1 : 0,
        max_select: Number(modifierMax.value),
        options,
      }),
    });
    await refreshAdmin();
    manageModifiers(productId);
  } catch (error) {
    toast(error.message, true);
  }
}

async function deleteModifierGroup(groupId, productId) {
  if (!confirm("Delete this modifier group?")) return;
  try {
    await api(`/api/admin/modifier-groups/${groupId}`, { method: "DELETE" });
    await refreshAdmin();
    manageModifiers(productId);
  } catch (error) {
    toast(error.message, true);
  }
}

async function updateModifierOption(optionId, value, available) {
  try {
    await api(`/api/admin/modifier-options/${optionId}`, {
      method: "PATCH",
      body: JSON.stringify({ price_cents: Math.round(Number(value) * 100), available: Boolean(available) }),
    });
    await refreshAdmin();
  } catch (error) {
    toast(error.message, true);
  }
}

async function toggleModifierOption(optionId, available) {
  try {
    await api(`/api/admin/modifier-options/${optionId}`, { method: "PATCH", body: JSON.stringify({ available }) });
    await refreshAdmin();
  } catch (error) {
    toast(error.message, true);
  }
}

function renderStaff() {
  staffList.innerHTML = adminState.users.map((user) => `
    <article class="manage-row user-row">
      <div class="avatar">${esc(user.display_name[0])}</div>
      <div><span>${esc(user.role)}</span><strong>${esc(user.display_name)}</strong><small>${esc(user.username)}</small>${user.must_change_password ? `<span class="security-flag">Default password</span>` : ""}</div>
      <button class="availability ${user.active ? "on" : "off"}" onclick="toggleUser(${user.id}, ${!user.active})">${user.active ? "Active" : "Disabled"}</button>
      <button onclick="resetPin(${user.id})">Reset PIN</button>
      ${user.role === "waiter" ? `<button class="danger-outline" onclick="deleteServer(${user.id})">Delete server</button>` : ""}
    </article>`).join("");
}

function openNewUser() {
  adminFormBody.innerHTML = `
    <h2>Νέος χρήστης</h2>
    <label>Username<input id="newUsername"></label>
    <label>Όνομα<input id="newDisplay"></label>
    <label>Ρόλος<select id="newRole"><option value="waiter">Waiter</option><option value="admin">Admin</option></select></label>
    <label>Κωδικός / PIN<input id="newPassword" type="password"></label>
    <button class="primary xl" onclick="createUser()">Δημιουργία</button>`;
  adminFormDialog.showModal();
}

async function createUser() {
  try {
    await api("/api/admin/users", {
      method: "POST",
      body: JSON.stringify({ username: newUsername.value, display_name: newDisplay.value, role: newRole.value, password: newPassword.value }),
    });
    adminFormDialog.close();
    await refreshAdmin();
  } catch (error) {
    toast(error.message, true);
  }
}

async function toggleUser(userId, active) {
  try {
    await api(`/api/admin/users/${userId}`, { method: "PATCH", body: JSON.stringify({ active }) });
    await refreshAdmin();
  } catch (error) {
    toast(error.message, true);
  }
}

async function resetPin(userId) {
  const password = prompt("Νέος κωδικός / PIN");
  if (!password) return;
  try {
    await api(`/api/admin/users/${userId}`, { method: "PATCH", body: JSON.stringify({ password }) });
    toast("Ο κωδικός άλλαξε");
  } catch (error) {
    toast(error.message, true);
  }
}

async function deleteServer(userId) {
  const user = adminState.users.find((entry) => entry.id === userId);
  const displayName = user?.display_name || `#${userId}`;
  if (!confirm(`Delete server profile “${displayName}”? The profile will no longer be able to log in. Historical orders and audit records will remain available.`)) return;
  const reason = prompt("Reason for deleting this server profile");
  if (!reason || reason.trim().length < 3) return;
  try {
    await api(`/api/admin/users/${userId}`, { method: "DELETE", body: JSON.stringify({reason}) });
    await refreshAdmin();
    toast("Server profile deleted");
  } catch (error) {
    toast(error.message, true);
  }
}

function renderReports() {
  const report = adminState.report;
  reportCards.innerHTML = `
    <div class="stat"><span>Ημερομηνία</span><strong>${esc(report.date)}</strong></div>
    <div class="stat"><span>Πωλήσεις σήμερα</span><strong>${euro(report.sales_cents)}</strong></div>
    <div class="stat"><span>Πωλήσεις εβδομάδας</span><strong>${euro(report.week_sales_cents)}</strong><small>${esc(report.week_start)} – ${esc(report.week_end)}</small></div>
    <div class="stat"><span>Παραγγελίες εβδομάδας</span><strong>${report.week_order_count}</strong></div>
    <div class="stat"><span>Μέση απόδειξη</span><strong>${euro(report.order_count ? Math.round(report.sales_cents / report.order_count) : 0)}</strong></div>`;

  paymentBreakdown.innerHTML = `<h2>Τρόποι πληρωμής</h2>${report.payment_methods.map((method) => `<p class="report-line"><span>${esc(method.method)}</span><strong>${euro(method.total_cents)}</strong></p>`).join("") || "<p>Καμία πληρωμή.</p>"}`;
  auditList.innerHTML = `<h2>Activity log</h2><div class="audit-scroll">${adminState.audit.map((entry) => `<p><strong>${esc(entry.user_name || "System")}</strong> ${esc(entry.action)} <small>${esc(entry.entity_type)} #${entry.entity_id || ""} · ${esc(entry.created_at)}</small></p>`).join("")}</div>`;
}

async function loadCustomReport(){
  const start=reportStartDate.value,end=reportEndDate.value;
  if(!start||!end)return toast('Επιλέξτε ημερομηνίες έναρξης και λήξης',true);
  customReportResults.innerHTML='<div class="panel">Φόρτωση αναφοράς…</div>';
  try{
    const report=await api(`/api/admin/report?start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}`);
    const comparison=report.change_percent===null?'Δεν υπάρχουν στοιχεία προηγούμενης περιόδου':`${report.change_percent>=0?'+':''}${report.change_percent}% από την προηγούμενη περίοδο`;
    customReportResults.innerHTML=`
      <div class="stats-grid desktop-stats">
        <div class="stat"><span>Πωλήσεις περιόδου</span><strong>${euro(report.sales_cents)}</strong><small>${esc(report.start)} – ${esc(report.end)}</small></div>
        <div class="stat"><span>Παραγγελίες</span><strong>${report.order_count}</strong><small>Μέση απόδειξη ${euro(report.average_cents)}</small></div>
        <div class="stat"><span>Σύγκριση</span><strong>${euro(report.previous_sales_cents)}</strong><small>${esc(comparison)}</small></div>
        <div class="stat"><span>Εκπτώσεις / διορθώσεις</span><strong>${euro(report.discounts_cents)}</strong><small>${report.corrections_count} διορθώσεις · ${euro(report.corrections_cents)}</small></div>
        <div class="stat"><span>MANOS δωρεάν προϊόντα</span><strong>${report.complimentary_quantity}</strong><small>τεμάχια</small></div>
      </div>
      <div class="custom-report-grid">
        <section class="panel"><h2>Τρόποι πληρωμής</h2>${report.payment_methods.map(item=>`<p class="report-line"><span>${item.method==='cash'?'Μετρητά':'Κάρτα'} · ${item.payment_count}</span><strong>${euro(item.total_cents)}</strong></p>`).join('')||'<p>Δεν υπάρχουν πληρωμές.</p>'}</section>
        <section class="panel"><h2>Πωλήσεις ανά σερβιτόρο</h2>${report.waiters.map(item=>`<p class="report-line"><span>${esc(item.waiter_name)} · ${item.order_count}</span><strong>${euro(item.total_cents)}</strong></p>`).join('')||'<p>Δεν υπάρχουν στοιχεία.</p>'}</section>
        <section class="panel"><h2>Δημοφιλή προϊόντα</h2>${report.products.map(item=>`<p class="report-line"><span>${esc(item.product_name)} · ${item.quantity}</span><strong>${euro(item.total_cents)}</strong></p>`).join('')||'<p>Δεν υπάρχουν κλειστές παραγγελίες.</p>'}</section>
      </div>`;
  }catch(error){customReportResults.innerHTML='';toast(error.message,true)}
}

function initializeReportDates(){
  if(!window.reportStartDate||reportStartDate.value)return;
  const today=new Date(),start=new Date(today);start.setDate(today.getDate()-today.getDay()+1);
  const local=date=>`${date.getFullYear()}-${String(date.getMonth()+1).padStart(2,'0')}-${String(date.getDate()).padStart(2,'0')}`;
  reportStartDate.value=local(start);reportEndDate.value=local(today);
}

async function loadManosDeletionReport(){
  if(!isManosAccount||!window.manosDeletionRows)return;
  manosDeletionRows.innerHTML='<p class="muted">Φόρτωση διαγραφών…</p>';
  try{
    manosDeletionState=await api('/api/manos/removal-report');
    const selected=manosDeletionWaiter.value;
    manosDeletionWaiter.innerHTML='<option value="">Όλοι οι σερβιτόροι</option>'+manosDeletionState.waiters.map(waiter=>`<option value="${waiter.id}">${esc(waiter.display_name)}</option>`).join('');
    manosDeletionWaiter.value=selected;
    renderManosDeletionReport();
  }catch(error){manosDeletionRows.innerHTML='';toast(error.message,true)}
}

function selectManosDeletionWaiter(waiterId){manosDeletionWaiter.value=String(waiterId);renderManosDeletionReport()}

function renderManosDeletionReport(){
  if(!isManosAccount||!window.manosDeletionRows)return;
  const waiterId=Number(manosDeletionWaiter.value||0),start=manosDeletionStart.value,end=manosDeletionEnd.value;
  const filtered=manosDeletionState.removals.filter(item=>(!waiterId||Number(item.waiter_user_id)===waiterId)&&(!start||String(item.created_at).slice(0,10)>=start)&&(!end||String(item.created_at).slice(0,10)<=end));
  manosWaiterDeletionSummary.innerHTML=manosDeletionState.waiters.map(waiter=>`<button class="${waiterId===Number(waiter.id)?'active':''}" onclick="selectManosDeletionWaiter(${waiter.id})"><strong>${esc(waiter.display_name)}</strong><span>${waiter.deletion_count} διαγραφές · ${waiter.deleted_quantity} τεμάχια</span><b>${euro(waiter.deleted_value_cents)}</b></button>`).join('');
  manosDeletionRows.innerHTML=filtered.length?filtered.map(item=>`<article><div><span class="status-pill">${item.removal_type==='draft_deleted'?'Διαγραφή πριν την αποστολή':'Αφαίρεση από παραγγελία'}</span><h3>${item.quantity} × ${esc(item.product_name)}</h3><p><strong>${esc(item.waiter_name)}</strong> · ${esc(item.table_name)} · Παραγγελία #${item.order_id}</p><small>${new Date(item.created_at).toLocaleString('el-GR')} · Ενέργεια από ${esc(item.actor_name)}</small>${item.reason?`<em>Αιτία: ${esc(item.reason)}</em>`:''}</div><b>${euro(item.quantity*item.unit_price_cents)}</b></article>`).join(''):'<div class="empty">Δεν υπάρχουν καταγεγραμμένες διαγραφές για αυτή την επιλογή.</div>';
}

function renderHistory() {
  closedOrders.innerHTML = adminState.closed_orders.map((order) => `
    <article class="manage-row">
      <div><span>${esc(order.table_name)} · ${order.status==='closed_without_payment'?'Closed without payment':esc(order.payment_method || "Paid")}</span><strong>Order #${order.id}</strong><small>${esc(order.waiter_name)} · ${esc(order.closed_at)}</small></div>
      <b>${euro(order.total_cents)}</b>
      <button class="button-link receipt-action" onclick="openReceipt(${order.id})">🧾 Απόδειξη</button>
      <button onclick="reopenHistory(${order.id})">Reopen</button>
    </article>`).join("") || '<div class="panel">Δεν υπάρχουν κλειστές παραγγελίες.</div>';
}

async function reopenHistory(orderId) {
  const order = adminState.closed_orders.find((entry) => entry.id === orderId);
  const reason = prompt("Reason for reopening this paid bill");
  if (!reason || reason.trim().length < 3) return;
  try {
    await api(`/api/orders/${orderId}/reopen`, { method: "POST", body: JSON.stringify({request_id:uid(),expected_version:order.version,reason}) });
    await refreshAdmin();
    toast("Order reopened");
  } catch (error) {
    toast(error.message, true);
  }
}

connectLive(async (event) => {
  if (event.event !== "connected") await refreshAdmin();
});
refreshAdmin();
initializeReportDates();


function formatBytes(bytes){
  const value=Number(bytes||0);if(value<1024)return `${value} B`;
  const units=['KB','MB','GB','TB'];let amount=value;let unit='B';
  for(const next of units){amount/=1024;unit=next;if(amount<1024)break}
  return `${amount.toFixed(amount>=100?0:amount>=10?1:2)} ${unit}`;
}
function formatUptime(seconds){
  const days=Math.floor(seconds/86400),hours=Math.floor(seconds%86400/3600),minutes=Math.floor(seconds%3600/60);
  return `${days?days+'d ':''}${hours}h ${minutes}m`;
}
function renderMaintenance(){
  const system=adminState?.system;if(!system)return;
  healthCards.innerHTML=`
    <div class="stat"><span>System</span><strong class="health-${system.status}">${esc(system.status)}</strong></div>
    <div class="stat"><span>Database</span><strong>${system.database.ok?'✓ Healthy':'⚠ Check'}</strong></div>
    <div class="stat"><span>Active sessions</span><strong>${system.active_sessions}</strong></div>
    <div class="stat"><span>Disk free</span><strong>${formatBytes(system.disk_free_bytes)}</strong></div>`;
  healthSummary.innerHTML=`<h2>Server health</h2>
    <div class="health-lines">
      <p><span>Uptime</span><strong>${formatUptime(system.uptime_seconds)}</strong></p>
      <p><span>Database size</span><strong>${formatBytes(system.database_size_bytes)}</strong></p>
      <p><span>SQLite WAL</span><strong>${formatBytes(system.wal_size_bytes)}</strong></p>
      <p><span>Quick check</span><strong>${esc(system.database.quick_check)}</strong></p>
      <p><span>Foreign-key errors</span><strong>${system.database.foreign_key_errors}</strong></p>
      <p><span>Application log</span><strong>${formatBytes(system.log_size_bytes)}</strong></p>
      <p><span>HTTPS</span><strong>${system.https_active?'Active':system.https_ready?'Ready — restart server':'Not configured'}</strong></p>
      <p><span>Session policy</span><strong>${system.session_hours}h max / ${system.idle_minutes}m idle</strong></p>
      <p><span>Failed logins (24h)</span><strong>${system.failed_logins_24h}</strong></p>
    </div>`;
  const warnings=[];
  if(!system.https_active)warnings.push(system.https_ready?'HTTPS certificate exists. Restart START-PDA.bat to activate it.':'HTTPS is not configured. Run scripts\\enable-https.ps1.');
  if(system.default_password_users.length)warnings.push(`${system.default_password_users.length} active account(s) still use an initial/default password.`);
  if(system.disk_free_bytes<500*1024*1024)warnings.push('Low disk space: less than 500 MB free.');
  if(!system.last_backup)warnings.push('No successful backup has been recorded yet.');
  securityWarnings.innerHTML=`<h2>Security status</h2>${warnings.length?`<div class="warning-list">${warnings.map(w=>`<p>⚠ ${esc(w)}</p>`).join('')}</div>`:'<div class="success-box">✓ No urgent warnings detected.</div>'}
    <p class="maintenance-note">LAN addresses: ${system.local_ips.map(ip=>`<code>${esc(ip)}</code>`).join(' ')}</p>`;
  backupList.innerHTML=system.backups.length?system.backups.map(backup=>`
    <article class="backup-row ${backup.status}">
      <div><strong>${esc(backup.filename)}</strong><small>${esc(backup.reason)} · ${esc(backup.created_at)} · ${formatBytes(backup.size_bytes)}</small></div>
      <span class="status-pill ${backup.status}">${esc(backup.status)}</span>
      ${backup.status==='success'?`<button class="danger-outline" onclick="restoreSystemBackup('${esc(backup.filename)}')">Restore</button>`:''}
    </article>`).join(''):'<p class="muted">No backups yet.</p>';
}
async function createSystemBackup(){
  try{toast('Creating consistent database backup…');await api('/api/admin/system/backup',{method:'POST'});await refreshAdmin();toast('Backup created successfully.')}catch(error){toast(error.message,true)}
}
async function runIntegrityCheck(){
  try{const result=await api('/api/admin/system/integrity-check',{method:'POST'});await refreshAdmin();toast(result.ok?'Database integrity is healthy.':'Database check found a problem.',!result.ok)}catch(error){toast(error.message,true)}
}
async function restoreSystemBackup(filename){
  if(!confirm(`Restore ${filename}? A safety backup will be created first and every device will be logged out.`))return;
  const password=prompt('Enter the administrator password to confirm restore:');if(!password)return;
  try{
    const result=await api('/api/admin/system/restore',{method:'POST',body:JSON.stringify({filename,admin_password:password})});
    alert(`Restore completed. Safety backup: ${result.safety_backup}. You must sign in again.`);location.href='/login?reason=restore';
  }catch(error){toast(error.message,true)}
}
async function revokeOtherSessions(){
  if(!confirm('Log out every other waiter and administrator device?'))return;
  try{const result=await api('/api/admin/system/revoke-sessions',{method:'POST'});toast(`${result.revoked} session(s) revoked.`);await refreshAdmin()}catch(error){toast(error.message,true)}
}
