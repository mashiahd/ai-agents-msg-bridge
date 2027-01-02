// A button with data-dialog-open opens that dialog. Esc and focus trapping are the browser's own.
for (const opener of document.querySelectorAll("[data-dialog-open]")) {
  const dialog = document.getElementById(opener.dataset.dialogOpen);
  opener.addEventListener("click", () => dialog.showModal());
  dialog.addEventListener("close", () => opener.focus());
}
for (const dialog of document.querySelectorAll("dialog")) {
  dialog.addEventListener("click", (event) => {
    // The panel fills the dialog, so only a backdrop click targets the dialog itself.
    if (event.target === dialog) dialog.close();
  });
}
window.matchMedia("(min-width: 64rem)").addEventListener("change", (event) => {
  if (event.matches) document.getElementById("drawer").close();
});
// A file that is too large is refused here, before it is sent for minutes and then refused by the server.
for (const input of document.querySelectorAll("input[data-max-bytes]")) {
  input.addEventListener("change", () => {
    const isTooLarge = [...input.files].some((file) => file.size > Number(input.dataset.maxBytes));
    document.getElementById(input.dataset.tooLarge).hidden = !isTooLarge;
    if (isTooLarge) input.value = "";
  });
}
// A second click while a form is on its way must not do the action twice.
for (const form of document.querySelectorAll('form[method="post"]')) {
  form.addEventListener("submit", (event) => {
    if (form.dataset.sent) event.preventDefault();
    form.dataset.sent = "yes";
  });
  window.addEventListener("pageshow", () => delete form.dataset.sent); // back in the browser: usable again
}
// "Tick all" ticks every box of its group, and the second time clears them. Without JavaScript it stays hidden.
for (const button of document.querySelectorAll("[data-check-all]")) {
  button.hidden = false;
  button.addEventListener("click", () => {
    const boxes = [...button.closest("fieldset").querySelectorAll('input[type="checkbox"]')];
    const isAll = boxes.every((box) => box.checked);
    for (const box of boxes) box.checked = !isAll;
  });
}
