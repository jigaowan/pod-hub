document.documentElement.classList.add("js");

async function copyText(button, value, inputEl) {
  if (inputEl) {
    inputEl.select();
  }
  const original = button.dataset.originalLabel || button.textContent.trim();
  button.dataset.originalLabel = original;
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(value);
    } else if (inputEl) {
      document.execCommand("copy");
    } else {
      const tmp = document.createElement("textarea");
      tmp.value = value;
      tmp.style.position = "fixed";
      tmp.style.opacity = "0";
      document.body.appendChild(tmp);
      tmp.select();
      document.execCommand("copy");
      tmp.remove();
    }
    button.textContent = "Copied ✓";
    button.classList.add("copied");
    window.clearTimeout(Number(button.dataset.copyTimer || 0));
    button.dataset.copyTimer = String(window.setTimeout(() => {
      button.textContent = original;
      button.classList.remove("copied");
    }, 1600));
  } catch {
    if (inputEl) inputEl.focus();
  }
}

document.addEventListener("click", async (event) => {
  const add = event.target.closest("[data-add-header]");
  if (add) {
    const rows = add.form.querySelector("[data-header-rows]");
    rows.append(document.getElementById("header-row-template").content.cloneNode(true));
    rows.lastElementChild.querySelector("input").focus();
    return;
  }
  const remove = event.target.closest("[data-remove-header]");
  if (remove) {
    remove.closest(".webhook-header").remove();
    return;
  }
  const copy = event.target.closest("[data-copy], [data-copy-text]");
  if (copy) {
    if (copy.dataset.copy) {
      const field = document.getElementById(copy.dataset.copy);
      if (field) await copyText(copy, field.value, field);
    } else if (copy.dataset.copyText) {
      await copyText(copy, copy.dataset.copyText, null);
    }
    return;
  }
  const opener = event.target.closest("[data-dialog]");
  if (opener) {
    const dlg = document.getElementById(opener.dataset.dialog);
    if (dlg) dlg.showModal();
    return;
  }
  if (event.target instanceof HTMLDialogElement) {
    const rect = event.target.getBoundingClientRect();
    const inside =
      rect.top <= event.clientY && event.clientY <= rect.bottom &&
      rect.left <= event.clientX && event.clientX <= rect.right;
    if (!inside) event.target.close();
  }
});

document.addEventListener("htmx:configRequest", (event) => {
  const token = document.querySelector('meta[name="csrf-token"]')?.content;
  if (token) event.detail.headers["X-CSRF-Token"] = token;
});

document.addEventListener("htmx:beforeRequest", (event) => {
  if (event.target.id === "overview-panel" && event.target.contains(document.activeElement)) {
    event.preventDefault();
  }
});
