import { WorkbenchApi } from "./core.mjs";
import { addTopicOptions, readResearchProfile } from "./profile-fields.mjs";

const $ = (id) => document.getElementById(id);
const api = new WorkbenchApi();
const tokenKey = "module-agent.auth.token.v1";
const status = (message) => { $("auth-status").textContent = message; $("auth-status").classList.toggle("error", Boolean(message)); };
function selectTab(name) {
  for (const tab of ["login", "register"]) {
    const active = tab === name;
    $(`${tab}-tab`).setAttribute("aria-selected", String(active));
    $(`${tab}-tab`).tabIndex = active ? 0 : -1;
    $(`${tab}-form`).hidden = !active;
  }
  status("");
}
addTopicOptions($("register-form"));
for (const name of ["login", "register"]) {
  $(`${name}-tab`).addEventListener("click", () => selectTab(name));
  $(`${name}-tab`).addEventListener("keydown", (event) => {
    if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
    event.preventDefault();
    const next = name === "login" ? "register" : "login";
    selectTab(next); $(`${next}-tab`).focus();
  });
  $(`${name}-form`).addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const button = form.querySelector('button[type="submit"]');
    button.disabled = true; status("");
    try {
      await configReady;
      const body = name === "login"
        ? { account: $("login-account").value.trim(), password: $("login-password").value }
        : {
            username: $("register-username").value.trim(),
            email: $("register-email").value.trim(),
            display_name: $("register-display").value.trim() || null,
            password: $("register-password").value,
            research_profile: {
              ...readResearchProfile(form),
              timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || "Asia/Shanghai",
            },
          };
      if (name === "register" && !body.research_profile.research_topics.length) {
        throw new Error("请填写至少一个兴趣方向。");
      }
      const result = await api.request(`/v1/auth/${name}`, { method: "POST", body });
      localStorage.setItem(tokenKey, result.access_token);
      window.location.replace("/");
    } catch (error) { status(`操作失败：${error.message}`); }
    finally { button.disabled = false; }
  });
}
const configReady = (async () => {
  const response = await fetch("/ui/config", { cache: "no-store" });
  if (!response.ok) throw new Error("无法读取 API 配置");
  api.prefix = (await response.json()).api_prefix.replace(/\/$/, "");
})();
try {
  await configReady;
  api.token = localStorage.getItem(tokenKey) || "";
  if (api.token) {
    try { await api.request("/v1/auth/me"); window.location.replace("/"); }
    catch (error) { if (error.status === 401) localStorage.removeItem(tokenKey); else status(`无法验证账号：${error.message}`); }
    api.token = "";
  }
} catch (error) { status(error.message); }
