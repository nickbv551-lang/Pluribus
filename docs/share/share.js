const app = window.Telegram?.WebApp;
const query = new URLSearchParams(location.search);
const id = query.get("id");
const until = Number(query.get("until"));
const choose = document.getElementById("choose");
const status = document.getElementById("status");

app?.ready();
if (app?.BackButton && app.isVersionAtLeast("6.1")) {
  app.BackButton.onClick(() => app.close());
  app.BackButton.show();
}

if (id && until * 1000 <= Date.now()) {
  status.textContent = "Время отправки истекло. Открой «Пригласить» ещё раз или перешли ролик из чата с ботом.";
} else if (id && app?.isVersionAtLeast("8.0") && typeof app.shareMessage === "function") {
  status.textContent = "Выбери друга, группу или канал. Telegram покажет сообщение перед отправкой.";
  choose.hidden = false;
  choose.addEventListener("click", () => {
    choose.disabled = true;
    try {
      app.shareMessage(id, sent => {
        choose.disabled = false;
        if (sent) {
          app.close();
        } else {
          status.textContent = "Отправка отменена или недоступна. Можно выбрать получателя снова или переслать ролик из чата с ботом.";
        }
      });
    } catch {
      choose.disabled = false;
      status.textContent = "Перешли ролик стрелкой в чате с ботом.";
    }
  });
}
