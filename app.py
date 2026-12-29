"""2026 Federal + Georgia tax estimator (Flask, Vercel-ready).
Every number lives in CONFIG. Edit it here, or paste JSON overrides in the UI's
"Advanced" box (deep-merged per request). Estimates only, not tax advice.
Sources: IRS Rev. Proc. 2025-32 (federal), Georgia HB 463 / GA DOR (state).
"""
import copy
from flask import Flask, request, jsonify, Response

app = Flask(__name__)

CONFIG = {
    "tax_year": 2026,
    "federal": {
        "standard_deduction": {"single": 16100, "mfj": 32200, "hoh": 24150, "mfs": 16100},
        "senior_extra_std": {"single": 2050, "hoh": 2050, "mfj": 1650, "mfs": 1650},
        # [upper_limit_of_bracket, rate]; None = no limit
        "brackets": {
            "single": [[12400, .10], [50400, .12], [105700, .22], [201775, .24], [256225, .32], [640600, .35], [None, .37]],
            "mfj":    [[24800, .10], [100800, .12], [211400, .22], [403550, .24], [512450, .32], [768700, .35], [None, .37]],
            "hoh":    [[17700, .10], [67450, .12], [105700, .22], [201750, .24], [256200, .32], [640600, .35], [None, .37]],
            "mfs":    [[12400, .10], [50400, .12], [105700, .22], [201775, .24], [256225, .32], [384350, .35], [None, .37]],
        },
        # long-term gains: [top of 0% band, top of 15% band]; 20% above
        "ltcg": {"single": [49450, 545500], "mfj": [98900, 613700], "hoh": [66200, 579600], "mfs": [49450, 306850]},
        "capital_loss_limit": 3000,
        # OBBBA deductions (tax years 2025-2028)
        "senior_deduction": 6000, "senior_phaseout_start": {"single": 75000, "hoh": 75000, "mfj": 150000, "mfs": 75000}, "senior_phaseout_rate": 0.06,
        "overtime_cap": {"single": 12500, "hoh": 12500, "mfj": 25000, "mfs": 12500},
        "tips_cap": 25000,
        "ot_tips_phaseout_start": {"single": 150000, "hoh": 150000, "mfj": 300000, "mfs": 150000},
        "ot_tips_phaseout_per_1000": 100,
        "child_tax_credit": 2200, "ctc_refundable_max": 1700,
        "ctc_phaseout_start": {"single": 200000, "hoh": 200000, "mfj": 400000, "mfs": 200000},
        "qbi_rate": 0.20,
    },
    "payroll": {
        "ss_rate": 0.062, "ss_wage_base": 184500, "medicare_rate": 0.0145,
        "addl_medicare_rate": 0.009,
        "addl_medicare_threshold": {"single": 200000, "hoh": 200000, "mfj": 250000, "mfs": 125000},
        "se_factor": 0.9235,
    },
    "georgia": {
        "flat_rate": 0.0499,
        "standard_deduction": {"single": 15000, "mfj": 30000, "hoh": 15000, "mfs": 15000},
        "dependent_exemption": 5000,
        "overtime_exclusion_cap": 1750, "tips_exclusion_cap": 1750,
    },
    "limits_reference": {  # informational, shown in UI hints
        "401k": 24500, "ira": 7500, "hsa_self": 4400, "hsa_family": 8750,
    },
}


def deep_merge(base, over):
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            deep_merge(base[k], v)
        else:
            base[k] = v
    return base


def bracket_tax(x, brackets):
    tax, prev = 0.0, 0.0
    for lim, rate in brackets:
        top = x if lim is None else min(x, lim)
        if top > prev:
            tax += (top - prev) * rate
        if lim is None or x <= lim:
            break
        prev = lim
    return tax


def marginal(x, brackets):
    for lim, rate in brackets:
        if lim is None or x <= lim:
            return rate
    return brackets[-1][1]


def calc(d, cfg):
    n = lambda k: float(d.get(k) or 0)
    st = d.get("status", "single")
    f, p, g = cfg["federal"], cfg["payroll"], cfg["georgia"]

    wages, se, stg, ltg, other = n("wages"), n("se_profit"), n("st_gains"), n("lt_gains"), n("other_income")
    k401, adj, item = n("pretax_401k"), n("adjustments"), n("itemized")
    kids, seniors = int(n("kids")), int(n("seniors"))
    ot, tips = n("overtime"), n("tips")
    fed_wh, ga_wh, est, oth_cr, ga_adj = n("fed_withheld"), n("ga_withheld"), n("estimated_paid"), n("other_credits"), n("ga_adjustments")

    # Spouse (joint filers only): Social Security wage cap applies per person
    sp_w, sp_k = (n("spouse_wages"), n("spouse_401k")) if st == "mfj" else (0.0, 0.0)
    w1 = wages
    wages += sp_w
    k401 += sp_k

    # Self-employment tax
    se_base = max(se, 0) * p["se_factor"]
    ss_room = max(0, p["ss_wage_base"] - w1)
    se_tax = min(se_base, ss_room) * p["ss_rate"] * 2 + se_base * p["medicare_rate"] * 2 if se_base else 0
    half_se = se_tax / 2

    # Capital gains netting
    total = stg + ltg
    if total <= 0:
        limit = f["capital_loss_limit"] / (2 if st == "mfs" else 1)  # MFS limit is half
        ord_cap, pref = max(total, -limit), 0
    elif stg >= 0 and ltg >= 0:
        ord_cap, pref = stg, ltg
    elif stg < 0:
        ord_cap, pref = 0, total
    else:
        ord_cap, pref = total, 0

    agi = wages + se + ord_cap + pref + other - k401 - adj - half_se

    std = f["standard_deduction"][st] + f["senior_extra_std"][st] * seniors
    ded = max(std, item)
    sen = max(0, f["senior_deduction"] * seniors - f["senior_phaseout_rate"] * max(0, agi - f["senior_phaseout_start"][st]))
    po = max(0, agi - f["ot_tips_phaseout_start"][st]) / 1000 * f["ot_tips_phaseout_per_1000"]
    ot_d = max(0, min(ot, f["overtime_cap"][st]) - po)
    tips_d = max(0, min(tips, f["tips_cap"]) - po)
    pre_qbi = max(0, agi - ded - sen - ot_d - tips_d)
    qbi = min(f["qbi_rate"] * max(0, se - half_se), f["qbi_rate"] * max(0, pre_qbi - pref)) if se > 0 else 0
    taxable = max(0, pre_qbi - qbi)

    pref_t = min(pref, taxable)
    ord_t = taxable - pref_t
    ord_tax = bracket_tax(ord_t, f["brackets"][st])
    z, f15 = f["ltcg"][st]
    a0 = min(pref_t, max(0, z - ord_t))
    a15 = max(0, min(ord_t + pref_t, f15) - max(ord_t, z))
    a15 = min(a15, pref_t - a0)
    a20 = pref_t - a0 - a15
    lt_tax = a15 * .15 + a20 * .20

    tax_before = ord_tax + lt_tax
    ctc = max(0, kids * f["child_tax_credit"] - 50 * max(0, agi - f["ctc_phaseout_start"][st]) / 1000)
    ctc_nonref = min(ctc, tax_before)
    earned = max(0, wages + se - half_se)
    ctc_ref = min(ctc - ctc_nonref, kids * f["ctc_refundable_max"], .15 * max(0, earned - 2500))
    oc = min(oth_cr, tax_before - ctc_nonref)
    fed_income_tax = tax_before - ctc_nonref - oc

    # Payroll taxes
    ss = (min(w1, p["ss_wage_base"]) + min(sp_w, p["ss_wage_base"])) * p["ss_rate"]
    med = wages * p["medicare_rate"]
    addl = max(0, wages + se_base - p["addl_medicare_threshold"][st]) * p["addl_medicare_rate"]
    payroll = ss + med + addl

    # Georgia
    ga_ded = g["standard_deduction"][st]
    ga_ex = kids * g["dependent_exemption"]  # assumes all kids are dependents
    ga_ot = min(ot, g["overtime_exclusion_cap"]) + min(tips, g["tips_exclusion_cap"])
    ga_taxable = max(0, agi - ga_ded - ga_ex - ga_ot - ga_adj)
    ga_tax = ga_taxable * g["flat_rate"]

    gross = wages + se + stg + ltg + other
    fed_total = fed_income_tax + se_tax + addl
    fed_due = fed_total - ctc_ref - fed_wh - est
    ga_due = ga_tax - ga_wh
    all_tax = fed_income_tax + se_tax + ga_tax + payroll  # payroll already includes addl Medicare
    r = lambda v: round(v, 2)
    pct = lambda v: round(100 * v / gross, 2) if gross > 0 else 0
    return {
        "gross_income": r(gross), "agi": r(agi), "federal_deduction_used": r(ded),
        "senior_deduction": r(sen), "overtime_deduction": r(ot_d), "tips_deduction": r(tips_d), "qbi_deduction": r(qbi),
        "federal_taxable_income": r(taxable), "federal_marginal_rate_pct": round(marginal(ord_t, f["brackets"][st]) * 100),
        "federal_income_tax": r(fed_income_tax), "ltcg_tax": r(lt_tax), "child_tax_credit_used": r(ctc_nonref + ctc_ref),
        "self_employment_tax": r(se_tax),
        "georgia_taxable_income": r(ga_taxable), "georgia_tax": r(ga_tax),
        "social_security_tax": r(ss), "medicare_tax": r(med + addl),
        "total_income_tax_fed_plus_ga": r(fed_income_tax + ga_tax),
        "total_all_taxes_incl_payroll": r(all_tax),
        "effective_income_tax_pct": pct(fed_income_tax + ga_tax),
        "effective_all_in_pct": pct(all_tax),
        "take_home_after_taxes_and_401k": r(gross - k401 - all_tax),
        "federal_balance_due_negative_is_refund": r(fed_due),
        "georgia_balance_due_negative_is_refund": r(ga_due),
    }


@app.post("/api/calc")
def api_calc():
    body = request.get_json(force=True) or {}
    cfg = deep_merge(copy.deepcopy(CONFIG), body.get("overrides"))
    return jsonify(calc(body.get("inputs", {}), cfg))


@app.get("/api/config")
def api_config():
    return jsonify(CONFIG)


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>2026 Tax Estimator: Federal + Georgia</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--fg:#14171a;--mut:#667085;--bd:#e4e7ec;--ac:#0b7a5f;--acs:#e3f4ee;--r:14px;--c1:#3b6fe0;--c2:#e08a3b;--c3:#8b5cf6;--c4:#98a2b3;--c5:#0b7a5f}
@media(prefers-color-scheme:dark){:root{--bg:#0f1114;--card:#191c21;--fg:#eef0f3;--mut:#9aa3af;--bd:#2a2f36;--ac:#34c79d;--acs:#13312a}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,-apple-system,Segoe UI,sans-serif}
header{padding:28px 20px 8px;max-width:1000px;margin:0 auto}h1{margin:0;font-size:26px}header p{margin:4px 0 0;color:var(--mut)}
.wrap{max-width:1000px;margin:0 auto;padding:12px 20px 40px;display:grid;grid-template-columns:1fr 1fr;gap:18px;align-items:start}
@media(max-width:800px){.wrap{grid-template-columns:1fr}}
.card{background:var(--card);border:1px solid var(--bd);border-radius:var(--r);padding:18px;margin-bottom:14px}
.card h2{font-size:13px;text-transform:uppercase;letter-spacing:.05em;color:var(--mut);margin:0 0 12px}
label.l{display:block;font-weight:600;margin:12px 0 6px}label.l small{font-weight:400;color:var(--mut)}
.seg{display:grid;grid-template-columns:repeat(2,1fr);gap:6px}.seg.three{grid-template-columns:repeat(3,1fr)}
.seg button{padding:10px;border:1px solid var(--bd);border-radius:10px;background:transparent;color:var(--fg);font:inherit;cursor:pointer}
.seg button.on{background:var(--acs);border-color:var(--ac);color:var(--ac);font-weight:600}
.money{display:flex;align-items:center;border:1px solid var(--bd);border-radius:10px;padding:0 12px;background:var(--card)}
.money:focus-within{border-color:var(--ac);box-shadow:0 0 0 3px var(--acs)}.money span{color:var(--mut)}
.money input{border:0;outline:0;background:transparent;color:var(--fg);font:inherit;padding:10px 6px;width:100%}
.money.big input{font-size:22px;font-weight:600}
input[type=range]{width:100%;accent-color:var(--ac)}
.step{display:flex;align-items:center;gap:14px}.step button{width:38px;height:38px;border-radius:50%;border:1px solid var(--bd);background:transparent;color:var(--fg);font-size:20px;cursor:pointer}
.step b{font-size:20px;min-width:24px;text-align:center}
details{border-top:1px solid var(--bd);padding:10px 0}details summary{cursor:pointer;font-weight:600}
.row2{display:grid;grid-template-columns:1fr 1fr;gap:10px}.hint{color:var(--mut);font-size:13px;margin-top:4px}
.res{position:sticky;top:12px}.hero{background:var(--ac);color:#fff;border-radius:var(--r);padding:20px;margin-bottom:14px}
.hero small{opacity:.85}.hero b{display:block;font-size:36px;line-height:1.15}
.stats{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-bottom:14px}.stats div{background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:12px}
.stats b{display:block;font-size:20px}.stats small{color:var(--mut)}
.bar{display:flex;height:16px;border-radius:8px;overflow:hidden;margin:8px 0 12px;background:var(--bd)}
.lg{display:flex;justify-content:space-between;padding:3px 0}.lg i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:8px}
.tip{background:var(--acs);color:var(--ac);border-radius:10px;padding:10px 12px;margin-bottom:14px;font-weight:500}
.badge{display:inline-block;padding:3px 10px;border-radius:99px;font-size:13px;font-weight:600}.ref{background:var(--acs);color:var(--ac)}.owe{background:#fde8e8;color:#b42318}
table{width:100%;border-collapse:collapse}td{padding:6px 0;border-bottom:1px solid var(--bd)}td:last-child{text-align:right;font-variant-numeric:tabular-nums}
.mg{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}.mg .money input{padding:8px 4px}.mg small{color:var(--mut)}
.fill{display:flex;gap:8px;align-items:center}.btn{padding:10px 14px;border:1px solid var(--bd);border-radius:10px;background:var(--acs);color:var(--ac);font:inherit;cursor:pointer;white-space:nowrap}
.bars{display:flex;align-items:flex-end;gap:4px;height:80px}.bars div{flex:1;background:var(--c1);border-radius:4px 4px 0 0}
.ml{display:flex;gap:4px}.ml span{flex:1;text-align:center;font-size:11px;color:var(--mut)}
.foot{color:var(--mut);font-size:12px;margin-top:10px}textarea{width:100%;border:1px solid var(--bd);border-radius:8px;background:var(--card);color:var(--fg);padding:8px}
</style></head><body>
<header><h1>2026 Tax Estimator</h1><p>Estimate your 2026 income and taxes, federal + Georgia. Enter income yearly or month by month and watch it update live.</p></header>
<div class="wrap"><div>
<div class="card"><h2>About you</h2>
<label class="l">Filing status</label><div class="seg" id="st"></div>
<label class="l">How do you want to enter income?</label><div class="seg" id="md"></div>
<div id="yr"><label class="l"><span id="wlt">Yearly salary</span> <small>(before taxes and 401k)</small></label>
<div class="money big"><span>$</span><input id="wages" type="number" inputmode="decimal" value="65000"></div>
<div id="sp" hidden><label class="l">Spouse's yearly salary <small>(before taxes and 401k)</small></label>
<div class="money big"><span>$</span><input id="spouse_wages" type="number" inputmode="decimal" value="0"></div></div></div>
<div id="mo" hidden><div id="g1"></div><div id="g2" hidden></div></div>
<label class="l">Children under 17</label><div class="step"><button type="button" id="km">&minus;</button><b id="kv">0</b><button type="button" id="kp">+</button></div>
<label class="l"><span id="k1t">401(k) contribution</span>: <b id="kl">$0</b> <small id="kp2"></small></label>
<input type="range" id="pretax_401k" min="0" max="24500" step="250" value="0">
<div id="sp2" hidden><label class="l">Spouse's 401(k): <b id="kl2">$0</b></label>
<input type="range" id="spouse_401k" min="0" max="24500" step="250" value="0"></div>
<div class="hint">2026 limit is $24,500 per person. Money here is taxed later, not now.</div></div>
<div class="card"><h2>Optional details</h2>
<details><summary>Side income &amp; investments</summary>
<label class="l">Self-employment / gig profit</label><div class="money"><span>$</span><input id="se_profit" type="number" value="0"></div>
<div class="row2"><div><label class="l">Short-term gain/loss</label><div class="money"><span>$</span><input id="st_gains" type="number" value="0"></div></div>
<div><label class="l">Long-term gain/loss</label><div class="money"><span>$</span><input id="lt_gains" type="number" value="0"></div></div></div>
<label class="l">Other income <small>(interest, etc.)</small></label><div class="money"><span>$</span><input id="other_income" type="number" value="0"></div></details>
<details><summary>Deductions &amp; credits</summary>
<label class="l">Age 65 or older</label><div class="seg three" id="sr"></div>
<label class="l">HSA, student loan interest, IRA <small>(total)</small></label><div class="money"><span>$</span><input id="adjustments" type="number" value="0"></div>
<label class="l">Itemized deductions <small>(only if bigger than standard)</small></label><div class="money"><span>$</span><input id="itemized" type="number" value="0"></div>
<div class="row2"><div><label class="l">Overtime pay</label><div class="money"><span>$</span><input id="overtime" type="number" value="0"></div></div>
<div><label class="l">Tips</label><div class="money"><span>$</span><input id="tips" type="number" value="0"></div></div></div></details>
<details><summary>Already paid <small>(to see refund or amount owed)</small></summary>
<label class="l">Federal tax withheld</label><div class="money"><span>$</span><input id="fed_withheld" type="number" value="0"></div>
<label class="l">Georgia tax withheld</label><div class="money"><span>$</span><input id="ga_withheld" type="number" value="0"></div>
<label class="l">Estimated payments made</label><div class="money"><span>$</span><input id="estimated_paid" type="number" value="0"></div></details>
<details><summary>Developer: override any rate</summary><textarea id="ov" rows="3" placeholder='{"georgia":{"flat_rate":0.0474}}'></textarea></details>
</div></div>
<div class="res" id="out"></div></div>
<script>
const S={status:"single",seniors:0,kids:0,mode:"y"},$=id=>document.getElementById(id),m=v=>(v<0?"-":"")+"$"+Math.abs(Math.round(v)).toLocaleString();
function seg(el,key,opts){el.innerHTML=opts.map(([v,l])=>`<button type="button" data-v="${v}">${l}</button>`).join("");
const mark=()=>[...el.children].forEach(b=>b.classList.toggle("on",b.dataset.v==S[key]));
el.onclick=e=>{const b=e.target.closest("button");if(b){S[key]=b.dataset.v;mark();go()}};mark()}
seg($("st"),"status",[["single","Single"],["mfj","Married, jointly"],["hoh","Head of household"],["mfs","Married, separately"]]);
seg($("sr"),"seniors",[["0","None"],["1","One person"],["2","Both"]]);
$("km").onclick=()=>{S.kids=Math.max(0,S.kids-1);$("kv").textContent=S.kids;go()};$("kp").onclick=()=>{S.kids++;$("kv").textContent=S.kids;go()};
const MN=["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];let filled=false;
const sum=p=>MN.reduce((a,_,i)=>a+(+$(`m${p}_${i}`).value||0),0),W1=()=>S.mode=="m"?sum(1):(+$("wages").value||0),W2=()=>S.mode=="m"?sum(2):(+$("spouse_wages").value||0);
function grid(el,p){el.innerHTML=`<label class="l"><span id="gt${p}"></span> <small>before taxes and 401k. Total: <b id="t${p}">$0</b></small></label>
<div class="fill"><div class="money"><span>$</span><input id="f${p}" type="number" placeholder="Same every month"></div><button type="button" class="btn">Fill all</button></div>
<div class="mg" style="margin-top:10px">${MN.map((n,i)=>`<div><small>${n}</small><div class="money"><span>$</span><input id="m${p}_${i}" type="number" value="0"></div></div>`).join("")}</div>`;
el.querySelector(".btn").onclick=()=>{const v=$("f"+p).value||0;MN.forEach((_,i)=>$(`m${p}_${i}`).value=v);go()}}
grid($("g1"),1);grid($("g2"),2);
seg($("md"),"mode",[["y","Yearly total"],["m","Month by month"]]);
const ids=["wages","pretax_401k","spouse_wages","spouse_401k","se_profit","st_gains","lt_gains","other_income","adjustments","itemized","overtime","tips","fed_withheld","ga_withheld","estimated_paid"];
function sync(){const j=S.status=="mfj",mo=S.mode=="m";
if(mo&&!filled){filled=true;const v=Math.round((+$("wages").value||0)/12),v2=Math.round((+$("spouse_wages").value||0)/12);MN.forEach((_,i)=>{$("m1_"+i).value=v;$("m2_"+i).value=v2})}
$("yr").hidden=mo;$("mo").hidden=!mo;$("sp").hidden=!j;$("g2").hidden=!j;$("sp2").hidden=!j;
$("gt1").textContent=j?"Your monthly income":"Monthly income";$("gt2").textContent="Spouse's monthly income";
$("wlt").textContent=j?"Your yearly salary":"Yearly salary";$("k1t").textContent=j?"Your 401(k)":"401(k) contribution"}
let seq=0;let t;function go(){sync();clearTimeout(t);t=setTimeout(run,200)}document.querySelectorAll("input,textarea").forEach(e=>e.oninput=go);
const inputs=extra=>{const o={...S};ids.forEach(i=>o[i]=$(i).value||0);o.pretax_401k=+o.pretax_401k+(extra||0);o.wages=W1();o.spouse_wages=W2();return o};
async function post(inp,ov){return (await fetch("/api/calc",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({inputs:inp,overrides:ov})})).json()}
async function run(){let ov={};try{ov=$("ov").value?JSON.parse($("ov").value):{}}catch(e){return}
const j=S.status=="mfj",k1=+$("pretax_401k").value,k2=j?+$("spouse_401k").value:0,k=k1+k2,w=W1()+(j?W2():0);$("t1").textContent=m(sum(1));$("t2").textContent=m(sum(2));$("kl").textContent=m(k1);$("kl2").textContent=m(k2);$("kp2").textContent=w?"("+Math.round(100*k/w)+"% of salary)":"";
const rid=++seq;const [r,r2]=await Promise.all([post(inputs(),ov),post(inputs(1000),ov)]);if(rid!==seq)return;
const mi=MN.map((_,i)=>(+$("m1_"+i).value||0)+(j?+$("m2_"+i).value||0:0)),mx=Math.max(...mi,1);
const bars=S.mode=="m"?`<div class="card"><h2>Income by month</h2><div class="bars">${mi.map((v,i)=>`<div title="${MN[i]}: ${m(v)}" style="height:${Math.max(3,100*v/mx)}%"></div>`).join("")}</div><div class="ml">${MN.map(n=>`<span>${n[0]}</span>`).join("")}</div></div>`:"";
const tax=r.total_income_tax_fed_plus_ga,pay=r.social_security_tax+r.medicare_tax+r.self_employment_tax,g=r.gross_income||1;
const parts=[["Federal income tax",r.federal_income_tax,"var(--c1)"],["Georgia income tax",r.georgia_tax,"var(--c2)"],["Social Security & Medicare",pay,"var(--c3)"],["401(k) savings",k,"var(--c4)"],["Take-home",Math.max(0,r.take_home_after_taxes_and_401k),"var(--c5)"]];
const saved=tax-r2.total_income_tax_fed_plus_ga,paid=(+$("fed_withheld").value)+(+$("ga_withheld").value)+(+$("estimated_paid").value);
const bal=r.federal_balance_due_negative_is_refund+r.georgia_balance_due_negative_is_refund;
const rows=[["Total income",r.gross_income],["Adjusted gross income (AGI)",r.agi],["Deduction used",r.federal_deduction_used],["Other deductions",r.senior_deduction+r.overtime_deduction+r.tips_deduction+r.qbi_deduction],["Federal taxable income",r.federal_taxable_income],["Georgia taxable income",r.georgia_taxable_income],["Child tax credit used",r.child_tax_credit_used]].filter(x=>x[1]||x[0].startsWith("Total")||x[0].startsWith("Adj"));
$("out").innerHTML=`<div class="hero"><small>Estimated federal + Georgia income tax</small><b>${m(tax)}</b><small>${r.effective_income_tax_pct}% of your income &middot; federal bracket ${r.federal_marginal_rate_pct}%</small></div>
<div class="stats"><div><small>2026 income</small><b>${m(r.gross_income)}</b></div><div><small>Take-home (est.)</small><b>${m(r.take_home_after_taxes_and_401k)}</b></div>
<div><small>Avg monthly take-home</small><b>${m(r.take_home_after_taxes_and_401k/12)}</b></div><div><small>All taxes incl. payroll</small><b>${r.effective_all_in_pct}%</b></div></div>
${k1<24500&&saved>0?`<div class="tip">Tip: each extra $1,000 in your 401(k) saves you about ${m(saved)} in tax this year.</div>`:""}
${bars}<div class="card"><h2>Where your income goes</h2><div class="bar">${parts.map(p=>`<div title="${p[0]}" style="width:${100*p[1]/g}%;background:${p[2]}"></div>`).join("")}</div>
${parts.map(p=>`<div class="lg"><span><i style="background:${p[2]}"></i>${p[0]}</span><b>${m(p[1])}</b></div>`).join("")}</div>
<div class="card"><h2>Refund or amount owed</h2>${paid?`<span class="badge ${bal<0?"ref":"owe"}">${bal<0?"Refund":"You owe"} ${m(Math.abs(bal))}</span><div class="hint">Federal ${m(r.federal_balance_due_negative_is_refund)} &middot; Georgia ${m(r.georgia_balance_due_negative_is_refund)} (negative = refund)</div>`:`<div class="hint">Open "Already paid" on the left and enter your withholding to see this.</div>`}</div>
<div class="card"><h2>How it was calculated</h2><table>${rows.map(x=>`<tr><td>${x[0]}</td><td>${m(x[1])}</td></tr>`).join("")}</table>
<div class="foot">Estimate only, not tax advice. Simplified: no EITC, Saver's Credit, NIIT, AMT or SALT cap. Rates: IRS Rev. Proc. 2025-32 and Georgia HB 463.</div></div>`}
sync();run();
</script></body></html>"""


@app.get("/")
def home():
    return Response(PAGE, mimetype="text/html")


if __name__ == "__main__":
    app.run(debug=True)