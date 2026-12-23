/** Добавляет подтверждение удаления и применяет сортировку при выборе. */
document.querySelectorAll("form[data-confirm]").forEach((form) => {
  form.addEventListener("submit", (event) => {
    if (!window.confirm("Удалить файл «" + form.dataset.confirm + "»?")) {
      event.preventDefault();
    }
  });
});

document.querySelectorAll("select[data-submit-on-change]").forEach((select) => {
  select.addEventListener("change", () => select.form.requestSubmit());
});
