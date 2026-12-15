"""The sign-in and sign-up pages. Plain server-rendered HTML, so they work before the dashboard's scripts have loaded."""
import datetime
import html

import auth                  # only for the lists of choices the sign-up questions offer

COPYRIGHT = '<footer class="copyright">Copyright © 2027 AYEIM LLC. All rights reserved</footer>'   # the same line sits in the bottom-right corner of every page

_CSS = """
:root{--bg:#050508;--card:#0c0c16;--line:#1c1c30;--line2:#2e2e50;--text:#fff;--muted:#8a9ab0;--blue:#4f8ef7;--cyan:#00d4ff;--red:#ff5c5c}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;min-height:100dvh;display:flex;align-items:center;justify-content:center;padding:24px 16px;background:var(--bg);color:var(--text);
  font:15px/1.45 Inter,system-ui,-apple-system,"Segoe UI",sans-serif;-webkit-text-size-adjust:100%}
/* The picture behind the page. A fixed layer rather than background-attachment, which phones handle badly; it stays put while the page scrolls. */
body::before{content:"";position:fixed;inset:0;z-index:-1;background:var(--bg) center/cover no-repeat}
/* The copyright line: fixed in the bottom-right corner of the screen, small, and never in the way of a click. */
.copyright{position:fixed;right:calc(10px + env(safe-area-inset-right));bottom:calc(4px + env(safe-area-inset-bottom));z-index:40;max-width:calc(100vw - 20px);padding:1px 8px;
  border-radius:6px;background:rgba(5,5,8,.8);color:var(--muted);font-size:11px;line-height:1.5;pointer-events:none}
body.bg-login::before{background-image:url(/bg-login.svg)}
body.bg-register::before{background-image:url(/bg-register.svg)}
/* The box and the notice are nearly opaque, so text stays easy to read over the picture. */
.card{width:100%;max-width:400px;background:rgba(12,12,22,.9);-webkit-backdrop-filter:blur(8px);backdrop-filter:blur(8px);border:1px solid var(--line2);border-radius:14px;padding:28px 26px;
  box-shadow:0 18px 60px rgba(0,0,0,.45)}
.brand{display:flex;align-items:center;gap:12px;margin-bottom:22px}
.brand img{width:40px;height:40px;border-radius:10px}
.brand b{display:block;font-size:19px;letter-spacing:-.4px}.brand b span{color:var(--cyan)}
.brand small{display:block;color:var(--muted);font-size:10px;letter-spacing:2px;text-transform:uppercase;font-weight:600}
h1{margin:0 0 4px;font-size:20px;letter-spacing:-.3px}
.sub{margin:0 0 20px;color:var(--muted);font-size:13px}
label{display:block;margin:14px 0 6px;color:var(--muted);font-size:11px;font-weight:700;letter-spacing:1px;text-transform:uppercase}
input[type=email],input[type=password],input[type=text]{width:100%;padding:12px;border-radius:9px;border:1px solid var(--line2);background:#10101e;color:var(--text);font-size:16px;font-family:inherit}
input:focus{outline:2px solid var(--blue);outline-offset:1px;border-color:var(--blue)}
.show{display:flex;align-items:center;gap:8px;margin:10px 0 0;color:var(--muted);font-size:13px;font-weight:500;letter-spacing:0;text-transform:none}
.show input{width:16px;height:16px;margin:0}
button{margin-top:20px;width:100%;min-height:46px;border:0;border-radius:9px;background:var(--blue);color:#fff;font-weight:800;font-size:15px;font-family:inherit;cursor:pointer}
button:hover{background:#3d7de0}
.note.invite{margin:0 0 16px;font-weight:500;line-height:1.5}
.note{margin:0 0 4px;padding:10px 12px;border:1px solid rgba(0,212,255,.3);background:rgba(0,212,255,.07);border-radius:9px;color:#bfeeff;font-weight:600;font-size:13px}
.err{margin:0 0 4px;padding:10px 12px;border:1px solid rgba(255,92,92,.35);background:rgba(255,92,92,.08);border-radius:9px;color:var(--red);font-weight:600;font-size:13px}
.hint{margin:6px 0 0;color:var(--muted);font-size:12px}
.alt{margin:20px 0 0;text-align:center;color:var(--muted);font-size:13px}
.pw-row{display:flex;align-items:center;justify-content:space-between;gap:10px;margin:10px 0 0}
.pw-row .show{margin:0}
.forgot{font-size:13px;white-space:nowrap}
.ok{margin:0 0 4px;padding:10px 12px;border:1px solid rgba(0,230,118,.35);background:rgba(0,230,118,.08);border-radius:9px;color:#5dffa5;font-weight:600;font-size:13px}
a{color:var(--cyan);font-weight:700;text-decoration:none}a:hover{text-decoration:underline}
.wrap{width:100%;max-width:400px}
.disclaimer{margin-top:16px;padding:16px 18px;border:1px solid var(--line2);border-radius:12px;background:rgba(12,12,22,.88);-webkit-backdrop-filter:blur(8px);backdrop-filter:blur(8px);color:#a9b6c8;font-size:12px;line-height:1.55}
.disclaimer ul{margin:0;padding-left:18px}
.disclaimer li+li{margin-top:8px}
.disclaimer b{color:#d5deeb}
.disclaimer p{margin:10px 0 0}
.step .disclaimer{margin:12px 0 4px;-webkit-backdrop-filter:none;backdrop-filter:none}      /* on the last page it sits inside the box, so it needs no blur of its own */
.opt.accept{margin-top:12px;font-weight:600}
/* the questions on the sign-up form */
select,input[type=number],input[type=date]{width:100%;padding:12px;border-radius:9px;border:1px solid var(--line2);background:#10101e;color:var(--text);font-size:16px;font-family:inherit}
select:focus,input[type=number]:focus{outline:2px solid var(--blue);outline-offset:1px;border-color:var(--blue)}
input[type=date]{-webkit-appearance:none;appearance:none;display:block;min-width:0;min-height:46px}      /* iPhones otherwise draw it narrower and shorter than the rest */
fieldset{margin:18px 0 0;padding:0;border:0;min-width:0}
legend{padding:0;margin:0 0 6px;color:var(--muted);font-size:11px;font-weight:700;letter-spacing:1px;text-transform:uppercase}
legend small{text-transform:none;letter-spacing:0;font-weight:600}
/* one page at a time: with JavaScript the form gets .wizard and only the page marked .on shows; without it every page shows, one under another */
.step + .step{margin-top:26px;padding-top:6px;border-top:1px solid var(--line2)}
.wizard .step{display:none}.wizard .step.on{display:block}
.wizard .step + .step{margin-top:0;padding-top:0;border-top:0}
.eyebrow{margin:18px 0 2px;color:var(--cyan);font-size:11px;font-weight:700;letter-spacing:1px;text-transform:uppercase}
.step h2{margin:0 0 6px;font-size:18px;letter-spacing:-.3px}
.step .sub{margin:0 0 12px}
.sr{position:absolute;width:1px;height:1px;margin:-1px;padding:0;border:0;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
.progress{display:none;margin:0 0 4px;color:var(--muted);font-size:12px;font-weight:600}
.wizard .progress{display:block}
.progress .track{height:4px;margin-top:6px;border-radius:2px;background:var(--line2);overflow:hidden}
.progress .track i{display:block;height:100%;width:0;border-radius:2px;background:var(--blue);transition:width .2s}
.nav{display:flex;gap:10px}
.nav button{flex:1;width:auto}
.nav .back{flex:0 0 96px}
.nav .back,.nav .ghost{background:transparent;border:1px solid var(--line2);color:var(--text)}
.nav .back:hover,.nav .ghost:hover{background:#10101e}
.stepbtn{display:none}.wizard .stepbtn{display:block}
/* choose-any questions: pills, as in Settings */
.chips{display:flex;flex-wrap:wrap;gap:8px}
.chip{position:relative;display:block;margin:0;color:var(--text);font-size:13px;font-weight:700;letter-spacing:0;text-transform:none;cursor:pointer}
.chip input{position:absolute;opacity:0;width:1px;height:1px;margin:0}
.chip span{display:block;padding:10px 14px;border:1px solid var(--line2);border-radius:20px;background:#10101e}
.chip input:checked + span{border-color:var(--blue);background:rgba(79,142,247,.16)}
.chip input:checked + span::before{content:'✓';margin-right:6px;color:var(--blue);font-weight:900}
.chip input:focus-visible + span{outline:2px solid var(--blue);outline-offset:2px}
.other-box{margin-top:10px}
.wizard .other-box{display:none}.wizard .other-box.on{display:block}        /* a box for your own answer opens when "Other" is chosen */
.opt input:focus:not(:focus-visible){outline:none}      /* a page opens with its first choice focused: a ring there after a mouse click would look like it was already picked */
.opts{display:grid;gap:8px}
.opts.three{grid-template-columns:repeat(3,1fr)}
.opt{display:flex;align-items:flex-start;gap:10px;margin:0;padding:10px 12px;border:1px solid var(--line2);border-radius:9px;background:#10101e;color:var(--text);font-size:14px;font-weight:700;letter-spacing:0;text-transform:none;cursor:pointer}
.opt input{width:18px;height:18px;margin:1px 0 0;flex:none;accent-color:var(--blue)}
.opt small{display:block;margin-top:1px;color:var(--muted);font-size:12px;font-weight:500}
.alloc{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;align-items:end}
.alloc>div{display:flex;flex-direction:column;justify-content:flex-end}      /* a label that wraps onto two lines must not push its box lower than the others */
.alloc label{margin:0 0 6px}
.total{margin:8px 0 0;color:var(--muted);font-size:13px;font-weight:600}
.total.good{color:#5dffa5}.total.bad{color:var(--red)}
"""

# The terms a new account accepts on the last page of the sign-up form. If the wording changes, TERMS_VERSION must change with it: the
# version is what the activity log records against each acceptance (a test fails until both agree).
TERMS_VERSION = "2026-12-02"
TERMS = """<ul>
<li><b>For information only.</b> Aymetrix is provided for information purposes only. Nothing in it is financial, investment, tax or legal advice, or an offer or recommendation to buy or sell anything.</li>
<li><b>No liability for losses.</b> You use this app at your own risk. Prices and data may be delayed, incomplete or wrong, and predictions and AI answers can be mistaken. Any loss you may suffer from decisions made with the help of this app is yours alone, and Aymetrix and AYEIM Ventures cannot be held accountable for it.</li>
<li><b>US stock market only.</b> Aymetrix covers the US stock market only. Stocks and markets in other countries are not included.</li>
</ul>
<p>By creating an account you confirm that you have read and accepted this.</p>"""

_PLAN_SCRIPT = """<script>
(function(){var ids=['plan_stocks','plan_commodities','plan_ipos'],out=document.getElementById('plan-total');
function update(){var total=0,any=false;ids.forEach(function(id){var v=document.getElementById(id).value.trim();if(v!==''){any=true;total+=parseInt(v,10)||0;}});
out.textContent='Total: '+total+'%'+(total===100?' \u2713':'');out.className='total'+(any?(total===100?' good':' bad'):'');}
ids.forEach(function(id){document.getElementById(id).addEventListener('input',update);});update();})();
</script>"""

# The sign-up form one page at a time: Next and Back, with the browser's own message on whatever is missing. It only changes how the form
# is shown: it is still one form, sent once at the end (so a password is never passed from page to page), and the server checks everything.
_WIZARD_SCRIPT = """<script>
(function(){
var form=document.querySelector('form'),pages=Array.prototype.slice.call(form.querySelectorAll('.step')),current=1;
var label=document.getElementById('step-label'),bar=document.getElementById('step-bar'),intro=document.querySelector('.intro'),error=document.querySelector('.err');
var follows=document.getElementById('follows'),profession=document.getElementById('profession');
form.noValidate=true;                  // the browser would refuse to send a form that has unanswered fields on pages that are not showing
form.classList.add('wizard');
/* A page that doesn't fit what the person follows (sectors when they follow only commodities, or the other way round) is passed over. */
function applies(n){var skip=pages[n-1].getAttribute('data-skip');return !skip||follows.value!==skip}
function route(){var list=[];for(var n=1;n<=pages.length;n++)if(applies(n))list.push(n);return list}
/* The page that comes after page n, or 0 when n is the last one. */
function after(n){var list=route();for(var i=0;i<list.length;i++)if(list[i]>n)return list[i];return 0}
function progress(){var list=route(),at=list.indexOf(current)+1;label.textContent='Step '+at+' of '+list.length;bar.style.width=(100*at/list.length)+'%'}
function show(n,remember){
  current=Math.max(1,Math.min(pages.length,n)); if(!applies(current))current=after(current);
  pages.forEach(function(page,i){page.classList.toggle('on',i===current-1)});
  progress();
  if(intro)intro.hidden=current!==1; if(error)error.hidden=current!==1;
  if(remember)history.pushState({step:current},'');
  window.scrollTo(0,0);
  var first=pages[current-1].querySelector('input,select'); if(first)first.focus({preventScroll:true});
}
/* The first field on page n that is not filled in properly (carrying the message to show for it), or null. */
function problem(n){
  var page=pages[n-1],fields=Array.prototype.slice.call(page.querySelectorAll('input,select'));
  fields.forEach(function(f){f.setCustomValidity('')});
  var pw=page.querySelector('#password'),again=page.querySelector('#confirm');
  if(pw&&again&&again.value&&pw.value!==again.value)again.setCustomValidity("The two passwords don't match.");
  var accept=page.querySelector('input[name=accept]');
  if(accept&&!accept.checked)accept.setCustomValidity('Please accept the terms and conditions to create your account.');
  var markets=page.querySelectorAll('input[name=markets]');
  if(markets.length&&!page.querySelector('input[name=markets]:checked'))markets[0].setCustomValidity('Please choose at least one market.');
  var boxes=page.querySelectorAll('.alloc input');
  if(boxes.length){var sum=0;Array.prototype.forEach.call(boxes,function(b){sum+=parseInt(b.value||'0',10)||0});
    if(sum!==100)boxes[0].setCustomValidity('The three should add up to 100%. They add up to '+sum+'% now.')}
  for(var i=0;i<fields.length;i++)if(!fields[i].checkValidity())return fields[i];
  return null;
}
function next(){var bad=problem(current); if(bad){bad.reportValidity();return} var n=after(current); if(n)show(n,true)}
/* Every page that applies is in order: else go to the first one that isn't and say what is wrong. */
function allGood(){
  var list=route();
  for(var i=0;i<list.length;i++){var bad=problem(list[i]); if(bad){if(list[i]!==current)show(list[i],true); bad.reportValidity(); return false}}
  return true;
}
function openOtherBoxes(){
  Array.prototype.forEach.call(form.querySelectorAll('.other-box'),function(box){
    var name=box.getAttribute('data-for');
    box.classList.toggle('on',name==='profession'?profession.value==='__other':!!form.querySelector('input[name='+name+'][value=__other]:checked'));
  });
}
form.addEventListener('change',function(e){
  openOtherBoxes(); progress();
  if(e.target.value==='__other'){var box=e.target.closest('.step').querySelector('.other-box.on'); if(box)box.focus()}
});
form.addEventListener('click',function(e){
  var b=e.target.closest('button'); if(!b)return;
  if(b.classList.contains('next'))next(); else if(b.classList.contains('back'))history.back();
  else if(b.classList.contains('finish')&&allGood())form.submit();        // offered on page 1 when the form came back: the other answers are still filled in
});
form.addEventListener('submit',function(e){
  if(after(current)){e.preventDefault();next();return}              // Enter on an earlier page means Next, never Create account
  if(!allGood())e.preventDefault();
});
window.addEventListener('popstate',function(e){show(e.state&&e.state.step||1,false)});   // the browser's own Back button goes back one page too
history.replaceState({step:1},'');
openOtherBoxes();
show(1,false);
})();
</script>"""

_SHOW_SCRIPT = """<script>
document.getElementById('show').addEventListener('change',function(){
  document.querySelectorAll('input[data-pw]').forEach(function(i){i.type=this.checked?'text':'password'},this);
});
</script>"""


BACKDROPS = ("login", "register")       # the pictures behind the pages: /bg-login.svg and /bg-register.svg


def _page(title: str, body: str, below: str = "", backdrop: str = "login") -> str:
    """`body` goes in the box; `below` (already HTML) goes under it, outside the box. `backdrop` picks the picture behind the page."""
    if backdrop not in BACKDROPS:
        raise ValueError(f"unknown backdrop {backdrop!r}")
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><meta name="theme-color" content="#08080e"><meta name="color-scheme" content="dark">
<link rel="icon" type="image/png" href="/icon-192.png"><link rel="apple-touch-icon" href="/apple-touch-icon.png"><link rel="manifest" href="/manifest.webmanifest">
<title>{html.escape(title)} · Aymetrix</title><style>{_CSS}</style></head><body class="bg-{backdrop}"><div class="wrap">
<main class="card"><div class="brand"><img src="/icon-192.png" alt=""><div><b>Aymetrix</b><small>by AYEIM Ventures</small></div></div>
{body}</main>{below}</div>{COPYRIGHT}</body></html>"""


def _error(message: str) -> str:
    return f'<p class="err" role="alert">{html.escape(message)}</p>' if message else ""


# Messages a link can ask the sign-in page to show (by key, so a link can never put its own words on the page).
NOTICES = {
    "deleted": "Your account has been deleted. Changed your mind? Sign in within 30 days to restore it.",
}


def login_page(error: str = "", email: str = "", signup_open: bool = True, notice: str = "") -> str:
    alt = '<p class="alt">New here? <a href="/register">Create an account</a></p>' if signup_open else ""
    note = f'<p class="note" role="status">{html.escape(NOTICES[notice])}</p>' if notice in NOTICES and not error else ""
    return _page("Sign in", f"""<h1>Welcome back</h1><p class="sub">Sign in to see your portfolio, transactions and watchlist.</p>
{note}{_error(error)}
<form method="post" action="/login">
<label for="email">Email</label>
<input id="email" type="email" name="email" value="{html.escape(email, quote=True)}" autocomplete="username" inputmode="email" autocapitalize="none" spellcheck="false" required {'' if email else 'autofocus'}>
<label for="password">Password</label>
<input id="password" type="password" name="password" data-pw autocomplete="current-password" required {'autofocus' if email else ''}>
<div class="pw-row"><label class="show"><input type="checkbox" id="show"> Show password</label><a class="forgot" href="/forgot-password">Forgot password?</a></div>
<button type="submit">Sign in</button></form>{alt}{_SHOW_SCRIPT}""")


def _question_pages(answers=None) -> list:
    """The question pages (.step) of the sign-up form, in the order Settings lists things: one page about you (five optional fields),
    then one question per page, about what you follow (optional) and the five investor questions (needed). `answers` holds what was
    filled in before (after a mistake). The terms page comes after these (_terms_page)."""
    a = answers or {}
    esc = lambda v: html.escape(str(v), quote=True)

    def text(name, label, most, placeholder, autocomplete="off"):
        return (f'<label for="{name}">{label}</label><input id="{name}" type="text" name="{name}" maxlength="{most}" placeholder="{esc(placeholder)}" '
                f'autocomplete="{autocomplete}" value="{esc(a.get(name) or "")}">')

    def select(name, label, choices, required=False, labelled=False):
        """`labelled` shows the label: needed when the page holds more than this one box (else the page's heading says it)."""
        options = '<option value="">Choose…</option>' + "".join(
            f'<option value="{esc(k)}"{" selected" if a.get(name) == k else ""}>{html.escape(v)}</option>' for k, v in choices.items())
        hidden_label = "" if labelled else ' class="sr"'
        return f'<label{hidden_label} for="{name}">{label}</label><select id="{name}" name="{name}"{" required" if required else ""}>{options}</select>'

    def chips(name, label, choices, other_hint):
        """Choose any, plus "Other" with a box to type it in."""
        chosen = a.get(name) or []
        pills = "".join(f'<label class="chip"><input type="checkbox" name="{name}" value="{esc(k)}"{" checked" if k in chosen else ""}><span>{html.escape(v)}</span></label>'
                        for k, v in [*choices, ("__other", "Other")])
        own = (f'<input class="other-box" data-for="{name}" type="text" name="{name}_other" maxlength="{auth.MAX_OTHER}" placeholder="{esc(other_hint)}" '
               f'aria-label="Other: {label.lower()}" value="{esc(a.get(name + "_other") or "")}">')
        return f'<fieldset><legend class="sr">{label}</legend><div class="chips">{pills}</div>{own}</fieldset>'

    # about you: five short fields that share one page
    yesterday = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
    professions = {**{p: p for p in auth.PROFESSIONS}, "__other": "Other (type your own)"}
    about_you = (
        text("name", "Name", auth.MAX_NAME, "Your name", "name") + '<p class="hint">Shown at the top of the dashboard.</p>'
        + text("city", "Region / city", auth.MAX_CITY, "e.g. New York, Charlotte or Harrisburg", "address-level2")
        + f'<label for="birth_date">Date of birth</label><input id="birth_date" type="date" name="birth_date" min="1900-01-01" max="{yesterday}" '
        f'autocomplete="bday" value="{esc(a.get("birth_date") or "")}"><p class="hint">Nothing is saved unless you pick a date.</p>'
        + select("gender", "Gender", auth.GENDERS, labelled=True)
        + select("profession", "Profession", professions, labelled=True)
        + f'<input class="other-box" data-for="profession" type="text" name="profession_other" maxlength="{auth.MAX_PROFESSION}" placeholder="Your profession" '
        f'aria-label="Your profession" value="{esc(a.get("profession_other") or "")}">')

    # the investor questions
    risk = "".join(f'<label class="opt"><input type="radio" name="risk" value="{esc(k)}"{" checked" if a.get("risk") == k else ""} required>'
                   f'<span>{html.escape(v)}<small>{html.escape(auth.RISK_HINTS[k])}</small></span></label>' for k, v in auth.RISK_LEVELS.items())
    chosen = a.get("markets") or []
    markets = "".join(f'<label class="opt"><input type="checkbox" name="markets" value="{esc(k)}"{" checked" if k in chosen else ""}><span>{html.escape(v)}</span></label>'
                      for k, v in auth.MARKETS.items())
    alloc = "".join(f'<div><label for="plan_{k}">{html.escape(v)} %</label><input id="plan_{k}" name="plan_{k}" type="number" min="0" max="100" step="1" '
                    f'inputmode="numeric" placeholder="0" value="{esc(a.get("plan_" + k) or "")}"></div>' for k, v in auth.PLAN_BUCKETS.items())

    about, follow, needed = "Optional", "About your investing · optional", "About your investing"
    #  (group, id, title, question, control, the "follows" answer for which the page is passed over)
    pages = [
        (about, "about", "About you", "These can be left empty: just press Next. Only you and our administrators can see your answers, "
         "and you can change them any time in Settings.", about_you, ""),
        (follow, "range", "Investing range", "How much do you invest, in US dollars?", select("invest_range", "Investing range (US $)", auth.INVEST_RANGES), ""),
        (follow, "follows", "What do you follow?", "Stocks, commodities or both?", select("follows", "What do you follow?", auth.FOLLOWS), ""),
        (follow, "purposes", "Main purpose", "What do you want to use Aymetrix for? Choose any.",
         chips("purposes", "Main purpose", auth.PURPOSES.items(), "Your own answer"), ""),
        (follow, "sectors", "Sectors you're interested in", "Choose any.",
         chips("sectors", "Sectors", [(x, x) for x in auth.INTEREST_SECTORS], "e.g. Crypto, Gaming"), "commodities"),
        (follow, "commodities", "Commodities you're interested in", "Choose any.",
         chips("commodities", "Commodities", [(x, x) for x in auth.INTEREST_COMMODITIES], "e.g. Lithium, Uranium"), "stocks"),
        (needed, "return", "Expected returns", "What yearly return do you hope your investments will make?",
         select("expected_return", "Expected returns", auth.EXPECTED_RETURNS, required=True), ""),
        (needed, "risk", "Risk appetite", "How much risk are you comfortable with?",
         f'<fieldset><legend class="sr">Risk appetite</legend><div class="opts">{risk}</div></fieldset>', ""),
        (needed, "markets", "Markets you are interested in", "Choose any that apply.",
         f'<fieldset><legend class="sr">Markets you are interested in</legend><div class="opts three">{markets}</div>'
         '<p class="hint">Aymetrix covers the US stock market today.</p></fieldset>', ""),
        (needed, "salary", "Salary range", "Your yearly salary in US dollars. You can choose not to say; only you and our administrators can see your answers.",
         select("salary", "Salary range (per year, US $)", auth.SALARY_RANGES, required=True), ""),
        (needed, "plan", "Investment plan", "How do you plan to split your investments? The three should add up to 100%.",
         f'<fieldset><legend class="sr">Investment plan</legend><div class="alloc">{alloc}</div><p class="total" id="plan-total" aria-live="polite">Total: 0%</p></fieldset>', ""),
    ]
    # said once, on the first page of each group
    intros = {
        "range": "Also optional. Tells us what you use Aymetrix for, so we can make it more useful to you.",
        "return": "The last five questions are needed to create your account. You can change the answers later in Settings.",
    }
    out = []
    for number, (group, key, title, question, control, skip) in enumerate(pages, start=2):
        intro = f'<p class="sub">{intros[key]}</p>' if key in intros else ""
        forward = '<button type="button" class="stepbtn next">Next</button>'
        passed_over = f' data-skip="{skip}"' if skip else ""
        out.append(f'<section class="step" data-step="{number}"{passed_over} aria-labelledby="q-{key}"><p class="eyebrow">{group}</p>'
                   f'<h2 id="q-{key}">{title}</h2>{intro}<p class="sub">{question}</p>{control}'
                   f'<div class="nav"><button type="button" class="stepbtn back">Back</button>{forward}</div></section>')
    return out


def _terms_page(number: int, answers=None) -> str:
    """The last page of the sign-up form: the terms to read and the box that must be ticked to create the account."""
    ticked = " checked" if (answers or {}).get("accept") == "yes" else ""
    return (f'<section class="step" data-step="{number}" aria-labelledby="q-terms"><p class="eyebrow">Last step</p>'
            f'<h2 id="q-terms">Please read before you sign up</h2><p class="sub">Read this, then tick the box to create your account.</p>'
            f'<div class="disclaimer" role="group" aria-labelledby="q-terms">{TERMS}</div>'
            f'<label class="opt accept"><input type="checkbox" name="accept" value="yes"{ticked} required><span>I have read and accept these terms and conditions.</span></label>'
            '<div class="nav"><button type="button" class="stepbtn back">Back</button><button type="submit">Create account</button></div></section>')


def _invite_note(invite, reward, months) -> str:
    """The line on top of the sign-up page for someone who came through a member's invite link (referrals.py)."""
    if not invite:
        return ""
    who = html.escape(invite.get("first_name") or "A friend")
    return (f'<p class="note invite">🎁 <b>{who}</b> invited you. Create your account and you get a <b>${reward} reward</b>: it unlocks '
            f'once you have paid for {months} months of any plan, and comes off your next bill.</p>'
            f'<input type="hidden" name="ref" value="{html.escape(invite.get("code") or "", quote=True)}">')


def register_page(error: str = "", email: str = "", needs_code: bool = False, closed: bool = False, answers=None, invite=None,
                  reward: int = 10, months: int = 3) -> str:
    if closed:
        return _page("Create account", """<h1>Sign-ups are closed</h1><p class="sub">New accounts can't be created right now. Ask the owner of this app for access.</p>
<p class="alt"><a href="/login">Back to sign in</a></p>""", backdrop="register")
    code = ('<label for="code">Invite code</label><input id="code" type="text" name="code" autocomplete="off" autocapitalize="none" spellcheck="false" required>'
            if needs_code else "")
    pages = _question_pages(answers)
    if answers is None:
        forward = '<div class="nav"><button type="button" class="stepbtn next">Next</button></div>'
    else:                       # the form came back after a mistake: nobody should have to click through every page again
        forward = ('<div class="nav"><button type="button" class="stepbtn next ghost">Next</button><button type="button" class="stepbtn finish">Create account</button></div>'
                   '<p class="hint stepbtn">Your other answers are kept. Create account sends them as they are; Next takes you through them.</p>')
    questions = "\n".join([*pages, _terms_page(len(pages) + 2, answers)])
    return _page("Create account", f"""<h1>Create your account</h1><p class="sub intro">Your portfolio, transactions and watchlist stay private to you. New accounts start on the free plan, which opens the Home tab.</p>
{_error(error)}
<form method="post" action="/register">
{_invite_note(invite, reward, months)}
<div class="progress" aria-live="polite"><span id="step-label">Step 1 of {len(pages) + 2}</span><div class="track"><i id="step-bar"></i></div></div>
<div class="step on" data-step="1">
<label for="email">Email</label>
<input id="email" type="email" name="email" value="{html.escape(email, quote=True)}" autocomplete="username" inputmode="email" autocapitalize="none" spellcheck="false" required autofocus>
<label for="password">Password</label>
<input id="password" type="password" name="password" data-pw autocomplete="new-password" minlength="8" required>
<p class="hint">At least 8 characters.</p>
<label for="confirm">Confirm password</label>
<input id="confirm" type="password" name="confirm" data-pw autocomplete="new-password" minlength="8" required>
{code}
<label class="show"><input type="checkbox" id="show"> Show passwords</label>
{forward}
</div>
{questions}
</form>
<p class="alt">Already have an account? <a href="/login">Sign in</a></p>{_SHOW_SCRIPT}{_PLAN_SCRIPT}{_WIZARD_SCRIPT}""", backdrop="register")


def restore_page(email: str, token: str, deleted_on: str, remove_on: str, days_left: int) -> str:
    """Shown instead of a sign-in when the right password was given for an account its owner deleted less than 30 days ago.
    `token` proves the password was right (auth.make_restore_token), so the button needs no second password."""
    left = f"{days_left} day{'s' if days_left != 1 else ''}"
    return _page("Restore your account", f"""<h1>Restore your account?</h1>
<p class="sub">The account <b>{html.escape(email)}</b> was deleted on {html.escape(deleted_on)}. You have {left} left to restore it, until {html.escape(remove_on)}.</p>
<p class="sub">After that it is permanently deleted, together with your portfolio, transactions, watchlist and price alerts, and it can't be recovered.</p>
<form method="post" action="/restore"><input type="hidden" name="token" value="{html.escape(token, quote=True)}">
<button type="submit">Restore my account</button></form>
<p class="alt"><a href="/login">No thanks, leave it deleted</a></p>""")


def notice_page(title: str, message: str, link: str = "/login", link_text: str = "Back to sign in", backdrop: str = "login") -> str:
    """A plain page for something that isn't a form mistake: waiting for approval, no access, accounts not set up yet."""
    return _page(title, f'<h1>{html.escape(title)}</h1><p class="sub">{html.escape(message)}</p><p class="alt"><a href="{html.escape(link, quote=True)}">{html.escape(link_text)}</a></p>', backdrop=backdrop)


def pending_page(email: str = "") -> str:
    who = f" for {email}" if email else ""
    return notice_page("Waiting for approval", f"Your account{who} has been created. An administrator needs to approve it before you can sign in. Please check back later.", backdrop="register")


def blocked_page() -> str:
    return notice_page("No access", "This account doesn't have access to Aymetrix. If you think that's a mistake, please contact the administrator.")


# ── forgot password ──

def forgot_page(error: str = "", email: str = "") -> str:
    return _page("Forgot password", f"""<h1>Forgot your password?</h1><p class="sub">Enter the email you signed up with. We'll email you a link to choose a new password.</p>
{_error(error)}
<form method="post" action="/forgot-password">
<label for="email">Email</label>
<input id="email" type="email" name="email" value="{html.escape(email, quote=True)}" autocomplete="username" inputmode="email" autocapitalize="none" spellcheck="false" required autofocus>
<button type="submit">Send reset link</button></form>
<p class="alt"><a href="/login">Back to sign in</a></p>""")


def reset_sent_page(email: str, minutes: int) -> str:
    """The same answer whether or not the email has an account, so nobody can use this page to find out."""
    return _page("Check your email", f"""<h1>Check your email</h1>
<p class="sub">If an account exists for <b>{html.escape(email)}</b>, we've sent a link to reset the password. It works for {int(minutes)} minutes and can be used once.</p>
<p class="sub">Nothing there after a few minutes? Check your spam folder, or <a href="/forgot-password">ask for another link</a>.</p>
<p class="alt"><a href="/login">Back to sign in</a></p>""")


def reset_page(token: str, error: str = "") -> str:
    return _page("Choose a new password", f"""<h1>Choose a new password</h1><p class="sub">After this, you'll be signed out everywhere and can sign in with the new password.</p>
{_error(error)}
<form method="post" action="/reset-password">
<input type="hidden" name="token" value="{html.escape(token, quote=True)}">
<label for="password">New password</label>
<input id="password" type="password" name="password" data-pw autocomplete="new-password" minlength="8" required autofocus>
<p class="hint">At least 8 characters.</p>
<label for="confirm">Repeat new password</label>
<input id="confirm" type="password" name="confirm" data-pw autocomplete="new-password" minlength="8" required>
<label class="show"><input type="checkbox" id="show"> Show passwords</label>
<button type="submit">Save new password</button></form>{_SHOW_SCRIPT}""")


def reset_expired_page() -> str:
    return _page("Link expired", """<h1>This link has expired</h1>
<p class="sub">Reset links work for a limited time and only once. Please ask for a new one.</p>
<p class="alt"><a href="/forgot-password">Send a new link</a> &nbsp;·&nbsp; <a href="/login">Back to sign in</a></p>""")


def reset_done_page() -> str:
    return _page("Password changed", """<h1>Password changed</h1>
<p class="ok" role="status">Your new password is saved. You've been signed out everywhere.</p>
<p class="alt"><a href="/login">Sign in</a></p>""")


# ── email changes ──

def confirm_email_page(token: str, new_email: str, error: str = "") -> str:
    """The link in the confirmation email opens this page; the change happens when the button is pressed (email
    programs that open links to scan them can't change anything by doing so)."""
    return _page("Confirm new email", f"""<h1>Confirm your new email</h1>
<p class="sub">Your Aymetrix account will use <b>{html.escape(new_email)}</b> from now on. Your portfolio, transactions and settings stay as they are.</p>
{_error(error)}
<form method="post" action="/confirm-email">
<input type="hidden" name="token" value="{html.escape(token, quote=True)}">
<button type="submit">Confirm new email</button></form>
<p class="alt"><a href="/">Back to the dashboard</a></p>""")


def email_link_expired_page() -> str:
    return _page("Link expired", """<h1>This link has expired</h1>
<p class="sub">Email confirmation links work for a limited time and only once. You can ask for a new one in Settings → Account.</p>
<p class="alt"><a href="/settings#account">Open Settings</a> &nbsp;·&nbsp; <a href="/login">Sign in</a></p>""")


def email_changed_page(new_email: str) -> str:
    return _page("Email changed", f"""<h1>Email changed</h1>
<p class="ok" role="status">Your account now uses {html.escape(new_email)}. Use it next time you sign in.</p>
<p class="alt"><a href="/">Go to the dashboard</a></p>""")

