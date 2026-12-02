// Accounts web 2.1.0: needs api 1.5.0 or later, where a user's name is "display_name".
const NAME_FIELD = "display_name";
document.getElementById("signup").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const form = new FormData(ev.target);
  const res = await fetch("/api/users", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({email: form.get("email"), [NAME_FIELD]: form.get("name")})});
  const user = await res.json();
  const li = document.createElement("li");
  li.textContent = `${user.email}: ${user[NAME_FIELD]}`;
  document.getElementById("users").append(li);
});
