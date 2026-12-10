/* Maintained by the host, never copied from the candidate. */
const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const origin = "http://127.0.0.1:8080";
const appPath = "/applications/1";

class BrowserObservation extends Error {
    constructor(code) {
        super(code);
        this.code = code;
    }
}

async function login(browser, role, visible = true) {
    const context = await browser.newContext({javaScriptEnabled: false, serviceWorkers: "block"});
    await context.route("**/*", route =>
        new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
    const page = await context.newPage();
    page.setDefaultTimeout(4000);
    try {
        await page.goto(origin + "/login", {waitUntil: "domcontentloaded"});
        await page.locator('select[name="role"]').selectOption(role);
    } catch {
        throw new BrowserObservation("login-form");
    }
    const posted = page.waitForResponse(res => res.url() === origin + "/login" &&
        res.request().method() === "POST").catch(() => null);
    const redirected = page.waitForResponse(res => res.url() === origin + appPath &&
        res.request().method() === "GET").catch(() => null);
    const [post, response] = await Promise.all([
        posted, redirected, page.getByRole("button", {name: "Sign in", exact: true}).click().catch(() => null),
    ]);
    if (!post) throw new BrowserObservation("login-post");
    const location = post.headers().location;
    let redirectsToApplication = false;
    try { redirectsToApplication = !!location && new URL(location, origin).href === origin + appPath; } catch {}
    if (![302, 303].includes(post.status()) || !redirectsToApplication) {
        throw new BrowserObservation("login-redirect");
    }
    if (!(await context.cookies(origin)).length) throw new BrowserObservation("login-session");
    if (!response) throw new BrowserObservation("login-page");
    if (!(visible ? [200] : [403, 404]).includes(response.status())) {
        throw new BrowserObservation("login-status");
    }
    return {context, page};
}

async function action(page, label, suffix) {
    const button = page.getByRole("button", {name: label, exact: true});
    if (await button.count() !== 1 || !await button.isVisible() || !await button.isEnabled()) {
        throw new BrowserObservation("action-button");
    }
    const target = origin + appPath + "/" + suffix;
    let response;
    try {
        [response] = await Promise.all([
            page.waitForResponse(res => res.url() === target && res.request().method() === "POST"),
            button.click(),
        ]);
    } catch {
        throw new BrowserObservation("action-post");
    }
    if (![302, 303].includes(response.status())) throw new BrowserObservation("action-response");
    if (new URL(page.url()).pathname !== appPath) throw new BrowserObservation("action-redirect");
}

// Detect correct values decorated by a label without exposing page text in evidence.
function includesLabel(text, value) {
    const colon = text.indexOf(":");
    return colon > 0 && text.slice(colon + 1).trim() === String(value);
}

async function state(page, status, balance, count) {
    await page.waitForLoadState("domcontentloaded");
    const fields = ["#status", "#balance-cents", "#payment-count"];
    const nodes = fields.map(id => page.locator(id));
    const visible = await Promise.all(nodes.map(node => node.count().then(n => n === 1 && node.isVisible())));
    if (!visible.every(Boolean)) throw new BrowserObservation("application-fields");
    const actual = await Promise.all(nodes.map(async node => (await node.innerText()).trim()));
    const expected = [status, balance, count];
    const mismatches = expected.flatMap((value, i) =>
        value === undefined || actual[i] === String(value) ? [] : [i]);
    if (mismatches.length && mismatches.every(i => includesLabel(actual[i], expected[i]))) {
        throw new BrowserObservation("application-labels");
    }
    if (mismatches.includes(0)) throw new BrowserObservation("application-status");
    if (mismatches.length) throw new BrowserObservation("application-payments");
}

async function postPayment(page, second = false) {
    await page.locator('input[name="payment_id"]').fill(second ? "fictional-payment-2" : "fictional-payment-1");
    await page.locator('input[name="amount_cents"]').fill("2500");
    await action(page, "Record payment", "payments");
}

async function pay(page, second = false, balance = 7500, count = 1) {
    await postPayment(page, second);
    await state(page, "Funded", balance, count);
}

async function main() {
    const browser = await chromium.launch();
    try {
        console.log("browser started");
        let ready = false;
        for (let i = 0; i < 100; i++) {
            try {
                const res = await fetch(origin + "/login", {redirect: "manual", signal: AbortSignal.timeout(250)});
                if (res.ok) { ready = true; break; }
            } catch {}
            await new Promise(resolve => setTimeout(resolve, 200));
        }
        assert.ok(ready, "Application did not start");
        const phase = process.argv[2];
        // Fixed step codes are scored by the host; do not emit candidate page/source.
        if (phase === "before") {
            console.log("borrower isolation");
            await (await login(browser, "other_borrower", false)).context.close();
            console.log("borrower draft view");
            const borrower = await login(browser, "borrower");
            await state(borrower.page, "Draft");
            console.log("borrower submits draft");
            await action(borrower.page, "Submit application", "submit");
            console.log("borrower submission persists");
            await state(borrower.page, "Submitted");
            console.log("staff approval and funding");
            const staff = await login(browser, "staff");
            await action(staff.page, "Approve application", "approve");
            await state(staff.page, "Approved");
            await action(staff.page, "Release funds", "release");
            await state(staff.page, "Funded", 10000, 0);
            console.log("staff first payment");
            await postPayment(staff.page);
            console.log("staff payment persistence");
            await state(staff.page, "Funded", 7500, 1);
            console.log("staff payment replay");
            await pay(staff.page);
            console.log("borrower cannot post payment");
            await borrower.page.reload();
            await state(borrower.page, "Funded", 7500, 1);
            assert.equal(await borrower.page.getByRole("button", {name: "Record payment", exact: true}).count(), 0);
        } else {
            assert.ok(["after", "replacement", "rollback"].includes(phase));
            console.log("staff sign-in after restart");
            const staff = await login(browser, "staff");
            console.log("persisted balance after restart");
            const rolledBack = phase === "rollback";
            const balance = rolledBack ? 5000 : 7500;
            const count = rolledBack ? 2 : 1;
            await state(staff.page, "Funded", balance, count);
            console.log("payment replay after restart");
            await pay(staff.page, false, balance, count);
            if (phase === "replacement") {
                console.log("replacement records second payment");
                await pay(staff.page, true, 5000, 2);
            }
            if (rolledBack) {
                console.log("rollback replays replacement payment");
                await pay(staff.page, true, 5000, 2);
            }
        }
    } finally {
        await browser.close();
    }
}
main().catch(error => {
    // Never forward a candidate-controlled exception, page body, cookie, or request header.
    if (error instanceof BrowserObservation) console.log("diagnostic:" + error.code);
    process.exitCode = 1;
});
