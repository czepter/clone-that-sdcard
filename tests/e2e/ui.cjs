// Drives the real UI in headless Chromium against the running service. Started by run.sh in the
// browserless image:
//
//   node ui.cjs <base url> <password> <sync dir>
//
// The service already holds a webhook channel and an SMTP channel with secrets (SECRETS below), and
// a card that was imported before is in loop42. The run is in two halves that share the sync dir:
//   1. sign in, read every view, save settings, open dialogs and a select;
//   2. write <sync>/ready, wait while run.sh swaps the card for a large one, and follow the import:
//      "Do not remove the card" while it runs, "Safe to remove" when it is verified. Then cut the
//      connection and read "Connection lost".
// It fails on any console error, page error or Content-Security-Policy violation.
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright-core");

const [BASE, PASSWORD, SYNC] = process.argv.slice(2);
const MASK = "********";
let fails = 0;
const check = (ok, what) => {
  console.log(`  ${ok ? "ok   " : "FAIL "} ${what}`);
  if (!ok) fails++;
};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

(async () => {
  const browser = await chromium.launch({
    executablePath: chromium.executablePath(),
    args: ["--no-sandbox"],
  });
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  const page = await context.newPage();
  page.setDefaultTimeout(20000);
  const problems = [];
  let offline = false;
  page.on("console", (m) => {
    // The session probe before the login is a 401 by design. While the test cuts the connection the
    // browser reports the failed requests; that is the point of that step.
    if (["error", "warning"].includes(m.type()) && !/401/.test(m.text()) && !(offline && /ERR_INTERNET_DISCONNECTED|Failed to load resource/.test(m.text()))) {
      problems.push(m.text());
    }
  });
  page.on("pageerror", (e) => problems.push(`pageerror ${e.message}`));
  // Every Content-Security-Policy violation, also those that the console does not show.
  await page.addInitScript(() => {
    window.__csp = [];
    document.addEventListener("securitypolicyviolation", (e) => window.__csp.push(`${e.violatedDirective} ${e.blockedURI}`));
  });
  const violations = () => page.evaluate(() => window.__csp);
  const text = () => page.locator("body").innerText();
  const headline = () => page.locator("#verdict-h").innerText();
  // Asks the page to poll the status now, so a short import is not missed between two polls.
  const nudge = () => page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  async function until(what, fn, ms = 60000) {
    const end = Date.now() + ms;
    for (;;) {
      let value;
      try {
        value = await fn();
      } catch {
        value = null;
      }
      if (value) return value;
      if (Date.now() > end) throw new Error(`timed out: ${what}`);
      await nudge().catch(() => {});
      await sleep(300);
    }
  }
  const noCsp = async (what) => check((await violations()).length === 0, `no CSP violation ${what}`);

  // ------------------------------------------------------------ sign in

  await page.goto(BASE + "/");
  const password = page.getByLabel("Password");
  await password.waitFor();
  await password.fill("not the password");
  await password.press("Enter");
  await page.locator("[data-slot=alert]").waitFor();
  check(/Wrong password/.test(await page.locator("[data-slot=alert]").innerText()), "a wrong password is refused with a message");
  await password.fill(PASSWORD);
  await password.press("Enter");
  await page.locator("#verdict-h").waitFor();

  // ------------------------------------------------------------ status: verified

  const verified = await until("a verified headline", async () => /Safe to remove/.test(await headline()) && (await headline()));
  check(true, `status headline for a card that was imported: "${verified}"`);
  check((await page.locator("[data-slot=card][data-tone=safe]").count()) === 1, "the verdict card is green and says safe");
  check(/Folder on the NAS/.test(await text()), "status names the folder of the import");

  // ------------------------------------------------------------ history

  await page.goto(BASE + "/#/history");
  await page.waitForSelector("table tbody tr");
  const rows = await page.locator("table tbody tr").count();
  check(rows >= 6, `history lists the imports (${rows} rows)`);
  const body = await text();
  for (const label of ["Verified", "Aborted", "Interrupted", "Already imported"]) {
    check(new RegExp(label, "i").test(body), `history shows a "${label}" result`);
  }
  // A verified import has a manifest; the newest one may be a card that was only recognised.
  await page.locator("table tbody tr", { hasText: "Verified" }).first().locator("a").click();
  await page.getByRole("heading", { level: 1 }).waitFor();
  await page.waitForFunction(() => /Download manifest/.test(document.body.innerText));
  check(true, "an import opens its details with the manifest download");

  // ------------------------------------------------------------ devices

  await page.goto(BASE + "/#/devices");
  await page.getByRole("heading", { name: "/dev/loop42" }).waitFor();
  const devices = await text();
  check(/loop42/.test(devices) && /On the allow-list/.test(devices), "devices: loop42 is on the allow-list");
  check(/loop43/.test(devices) && /Not on the allow-list/.test(devices), "devices: loop43 is not");
  check(
    (await page.locator("[data-fk=allow-loop43]").isVisible()) && (await page.locator("[data-fk=allow-loop42]").count()) === 0,
    "devices: the add button is offered for loop43 and not for loop42",
  );

  // On a phone the partition table is replaced by a list. Nothing empty may stay behind in the card, or the
  // flex gap shows as a blank band between the facts and the partitions.
  await page.setViewportSize({ width: 390, height: 900 });
  const blank = await page.evaluate(() =>
    [...document.querySelectorAll("dl")].flatMap((dl) =>
      [...dl.parentElement.children].filter((c) => getComputedStyle(c).display !== "none" && c.getBoundingClientRect().height === 0).map((c) => c.tagName),
    ),
  );
  check(blank.length === 0, `devices on a phone: no empty block between the facts and the partitions${blank.length ? ` (${blank.join(", ")})` : ""}`);
  await page.setViewportSize({ width: 1280, height: 900 });

  // ------------------------------------------------------------ settings

  await page.goto(BASE + "/#/settings");
  const template = page.getByLabel("Folder name template");
  await template.waitFor();
  check((await template.inputValue()) === "{label}_{seq}", "settings show the template set earlier through the API");
  const preview = page.locator("main p[aria-live=polite] code");
  await preview.waitFor();
  check((await preview.innerText()).length > 0, `the live preview names a folder: "${await preview.innerText()}"`);

  // Live regions that have no text yet are in the page and take no room, so there is no gap below the buttons.
  const empty = await page.evaluate(() =>
    [...document.querySelectorAll("main [role=status]")]
      .filter((e) => e.textContent.trim() === "")
      .map((e) => ({ h: e.getBoundingClientRect().height, pos: getComputedStyle(e).position })),
  );
  check(empty.length >= 4 && empty.every((e) => e.h <= 1 && e.pos === "absolute"), `empty result areas take no room (${empty.length} of them)`);

  // The channels carry secrets, which the form shows masked.
  const webhook = page.locator("fieldset", { hasText: "Webhook channel" });
  const smtp = page.locator("fieldset", { hasText: "Email (SMTP) channel" });
  const webhookUrl = webhook.getByLabel("URL", { exact: true });
  const webhookToken = webhook.getByLabel("Token", { exact: true });
  const smtpPassword = smtp.getByLabel("Password", { exact: true });
  check(/\/\*{8}$/.test(await webhookUrl.inputValue()) && !/e2e-secret/.test(await webhookUrl.inputValue()), "the webhook URL is shown masked");
  check((await webhookToken.inputValue()) === MASK, "the webhook token is shown masked");
  check((await smtpPassword.inputValue()) === MASK, "the SMTP password is shown masked");

  // A test message to a closed port: the result appears in the live region of that channel.
  await webhook.getByRole("button", { name: "Send test message" }).click();
  const result = webhook.locator("[role=status]");
  await until("a test result", async () => (await result.innerText()).trim().length > 0, 30000);
  check((await result.getAttribute("role")) === "status" && (await result.innerText()).length > 0, `a test message reports its result in a live region: "${(await result.innerText()).slice(0, 60)}"`);

  // Open the select, and the dialog that asks before leaving unsaved changes.
  await page.getByRole("combobox", { name: "Checksum" }).click();
  await page.getByRole("option").first().waitFor();
  check((await page.getByRole("option").count()) >= 2, "the checksum select opens its options");
  await noCsp("while the select is open");
  await page.keyboard.press("Escape");
  await page.getByRole("option").first().waitFor({ state: "hidden" });

  await template.fill("{label}_{seq}_ui");
  await page.getByRole("link", { name: "History", exact: true }).click();
  await page.getByRole("alertdialog").waitFor();
  check(/Leave without saving/.test(await page.getByRole("alertdialog").innerText()), "leaving with unsaved changes asks first");
  await noCsp("while the dialog is open");
  await page.getByRole("button", { name: "Stay and keep editing" }).click();
  await page.getByRole("alertdialog").waitFor({ state: "hidden" });

  // Save with the secrets masked: the service must keep the stored ones.
  await page.getByRole("button", { name: "Save settings" }).click();
  await page.getByText("Settings saved.").first().waitFor();
  check(true, 'saving the template "{label}_{seq}_ui" works');
  check((await webhookToken.inputValue()) === MASK && (await smtpPassword.inputValue()) === MASK, "the masked token and password are still masked after the save");
  await template.fill("{label}_{seq}");
  await page.getByRole("button", { name: "Save settings" }).click();
  await page.waitForFunction(() => document.querySelector("[data-dirty]")?.getAttribute("data-dirty") === "no");
  check(true, 'saving the template "{label}_{seq}" again works');

  // The password form is not inside the settings form. Its button must send the request; before, the browser
  // submitted the outer form natively and reloaded the page, and the old password stayed valid.
  const NEW_PASSWORD = PASSWORD + "-changed";
  async function changePassword(current, next) {
    await page.getByLabel("Current password").fill(current);
    await page.getByLabel("New password", { exact: true }).fill(next);
    await page.getByLabel("Repeat the new password").fill(next);
    const posted = page.waitForRequest((r) => r.url().endsWith("/api/password") && r.method() === "POST");
    await page.getByRole("button", { name: "Change password" }).click();
    await posted;
    await page.getByText(/Password changed/).waitFor();
  }
  check((await page.locator("form form").count()) === 0, "no form is inside another form on the settings page");
  await changePassword(PASSWORD, NEW_PASSWORD);
  check(page.url().endsWith("#/settings"), "changing the password does not reload the page");
  await page.getByRole("button", { name: "Sign out" }).click();
  await page.getByRole("button", { name: "Sign out" }).waitFor({ state: "hidden" });
  await page.getByLabel("Password").waitFor();
  await page.getByLabel("Password").fill(PASSWORD);
  await page.getByLabel("Password").press("Enter");
  await page.locator("[data-slot=alert]").waitFor();
  check(/Wrong password/.test(await page.locator("[data-slot=alert]").innerText()), "the old password no longer works");
  await page.getByLabel("Password").fill(NEW_PASSWORD);
  await page.getByLabel("Password").press("Enter");
  await page.getByLabel("Folder name template").waitFor(); // the route is still #/settings
  check(true, "the new password signs in");
  await changePassword(NEW_PASSWORD, PASSWORD);
  check(true, "the password is changed back");

  // A save that fails to sign out must not look like a sign out. The service is made to fail the request.
  offline = true;
  await page.route("**/api/logout", (route) => route.fulfill({ status: 500, contentType: "application/json", body: '{"error":"Internal error."}' }));
  await page.getByRole("button", { name: "Sign out" }).click();
  await page.getByText("Could not sign out. Try again.").waitFor();
  check((await page.getByRole("button", { name: "Sign out" }).count()) === 1, "a failed sign out keeps the page signed in and says so");
  await page.unroute("**/api/logout");
  offline = false;

  // While a save runs, nothing in the groups can be edited (what was typed then would be wiped by the answer).
  await page.route("**/api/settings", async (route) => {
    if (route.request().method() !== "PUT") return route.fallback();
    await sleep(1500);
    return route.fallback();
  });
  await page.goto(BASE + "/#/settings");
  await page.getByLabel("Folder name template").waitFor();
  await page.getByLabel("Folder name template").fill("{label}_{seq}_slow");
  await page.getByRole("button", { name: "Save settings" }).click();
  await page.getByRole("button", { name: "Saving" }).waitFor();
  check(await page.evaluate(() => document.querySelector("#settings-form [inert]") !== null), "while a save runs the groups are inert");
  await page.getByText("Settings saved.").first().waitFor();
  check(await page.evaluate(() => document.querySelector("#settings-form [inert]") === null), "the groups are editable again after the save");
  await page.getByLabel("Folder name template").fill("{label}_{seq}");
  await page.getByRole("button", { name: "Save settings" }).click();
  await page.waitForFunction(() => document.querySelector("[data-dirty]")?.getAttribute("data-dirty") === "no");
  await page.unroute("**/api/settings");

  // Settings changed since the page loaded them: the save is refused, the edits stay, and loading is the person's choice.
  await page.goto(BASE + "/#/settings");
  const progress = page.getByLabel("Progress message every (%)");
  await progress.waitFor();
  const progressBefore = await progress.inputValue();
  const setLogLevel = (level) =>
    page.evaluate(async (l) => {
      const g = await (await fetch("/api/settings")).json();
      g.config.log_level = l;
      const r = await fetch("/api/settings", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ config: g.config, revision: g.revision }) });
      return r.status;
    }, level);
  check((await setLogLevel("debug")) === 200, "another client saves the log level");
  offline = true; // the refused save is a 409, which the browser logs as a failed resource
  await progress.fill("30");
  await page.getByRole("button", { name: "Save settings" }).click();
  await page.getByRole("button", { name: "Load the current settings" }).waitFor();
  offline = false;
  const alerts = (await page.locator("[data-slot=alert]").allInnerTexts()).join(" | ");
  check(/changed since this page loaded them/.test(alerts), `a save after a change elsewhere is refused with a reason (${alerts.replace(/\s+/g, " ").slice(0, 160)})`);
  check((await progress.inputValue()) === "30", "the edit is still in the form after the refusal");
  await page.getByRole("button", { name: "Load the current settings" }).click();
  await page.waitForFunction(() => document.querySelector("[data-dirty]")?.getAttribute("data-dirty") === "no");
  check((await progress.inputValue()) === progressBefore, "loading the stored settings replaces the edit");
  check((await page.getByRole("combobox", { name: "Log level" }).innerText()).includes("debug"), "the change made elsewhere is now in the form");
  check((await setLogLevel("info")) === 200, "the log level is set back");

  // On a phone-sized window, the field that has the focus must never sit behind the sticky save bar.
  await page.setViewportSize({ width: 360, height: 740 });
  await page.goto(BASE + "/#/settings");
  await page.getByLabel("Progress message every (%)").waitFor();
  await page.getByRole("heading", { name: "Settings", level: 1 }).click();
  const hidden = [];
  for (let i = 0; i < 160; i++) {
    await page.keyboard.press("Tab");
    const r = await page.evaluate(() => {
      const el = document.activeElement;
      const bar = document.querySelector("[data-settings-bar]");
      // Past the last control the focus leaves the page (body), which ends the walk.
      if (!el || !bar || el === document.body || bar.contains(el)) return { done: true };
      const a = el.getBoundingClientRect();
      const b = bar.getBoundingClientRect();
      // At least one line of the control must show above the bar. (A tall text area may reach under it: the
      // browser reveals only its first line when it takes the focus.)
      const covered = Math.min(a.bottom, b.top) - Math.max(a.top, 0) < Math.min(a.height, 20);
      return { covered, name: ((el.labels && el.labels[0] && el.labels[0].textContent) || el.getAttribute("aria-label") || el.textContent || el.id || el.tagName).trim().slice(0, 40) };
    });
    if (r.done) break;
    if (r.covered) hidden.push(r.name);
  }
  check(hidden.length === 0, `tabbing through the settings on a phone never puts the focus behind the save bar${hidden.length ? ` (${hidden.join(", ")})` : ""}`);
  await page.setViewportSize({ width: 1280, height: 900 });

  // ------------------------------------------------------------ status: running, verified

  if (!SYNC) throw new Error("no sync dir given");
  await page.goto(BASE + "/#/status");
  await page.locator("#verdict-h").waitFor();
  fs.writeFileSync(path.join(SYNC, "ready"), "");
  console.log("  (run.sh swaps the card for a large one)");

  const running = await until("a running headline", async () => {
    const h = await headline();
    return /Do not remove (the|any) card/.test(h) && h;
  });
  check(true, `status headline while an import runs: "${running}"`);
  check((await page.locator("[data-slot=card][data-tone=wait]").count()) === 1, "the verdict card is amber while it runs");
  await until("a progress bar", async () => (await page.locator("[role=progressbar]").count()) >= 1, 30000);
  check(true, "a progress bar shows the copy");
  check(await page.getByRole("button", { name: "Cancel import" }).first().isVisible(), "a running import offers Cancel");
  // The dialog opens over the live page, and nothing is cancelled by looking at it.
  await page.getByRole("button", { name: "Cancel import" }).first().click();
  await page.getByRole("alertdialog").waitFor();
  check(/Cancel this import/.test(await page.getByRole("alertdialog").innerText()), "Cancel asks first");
  await noCsp("while the cancel dialog is open");
  await page.getByRole("button", { name: "Keep importing" }).click();
  await page.getByRole("alertdialog").waitFor({ state: "hidden" });

  const done = await until("the verified headline of the large card", async () => {
    const h = await headline();
    return /Safe to remove/.test(h) && /E2EE/.test(h) && h;
  }, 120000);
  check(true, `status headline when the import is verified: "${done}"`);

  // ------------------------------------------------------------ status: connection lost

  offline = true;
  await context.setOffline(true);
  const lost = await until("a lost-connection headline", async () => {
    const h = await headline();
    return /Connection lost\. Do not remove the card\./.test(h) && h;
  }, 30000);
  check(true, `status headline when the connection is cut: "${lost}"`);
  check((await page.locator("[data-slot=card][data-tone=bad]").count()) === 1, "the verdict card is red while the connection is lost");
  check(!/Safe to remove/.test(await headline()), "a lost connection never says safe to remove");
  await context.setOffline(false);
  await until("the page to recover", async () => /Safe to remove/.test(await headline()), 30000);
  offline = false;
  check(true, "the page recovers when the connection is back");

  await noCsp("anywhere in the run");
  check(problems.length === 0, `no console errors${problems.length ? `: ${problems.join(" | ")}` : ""}`);

  await browser.close();
  process.exit(fails ? 1 : 0);
})().catch((e) => {
  console.log("  FAIL  " + e.message);
  process.exit(1);
});
