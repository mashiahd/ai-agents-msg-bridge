// A button with data-copy copies that element, also in a part that was swapped in later.
// When the clipboard is not allowed, the text gets selected instead.
document.addEventListener("click", async (event) => {
  const button = event.target.closest("[data-copy]");
  if (!button) return;
  const source = document.getElementById(button.dataset.copy);
  const status = document.getElementById(button.dataset.copyStatus);
  status.textContent = "";
  try {
    await navigator.clipboard.writeText("value" in source ? source.value : source.textContent);
    status.textContent = button.dataset.copied;
  } catch {
    source.focus();
    if ("select" in source) source.select();
    else window.getSelection().selectAllChildren(source);
  }
});
