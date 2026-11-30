"""2026 Federal + Georgia tax estimator (Flask, Vercel-ready).
Every number lives in CONFIG. Edit it here, or paste JSON overrides in the UI's
"Advanced" box (deep-merged per request). Estimates only, not tax advice.
Sources: IRS Rev. Proc. 2025-32 (federal), Georgia HB 463 / GA DOR (state).
"""
import copy
from flask import Flask, request, jsonify, render_template_string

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

    # Self-employment tax
    se_base = max(se, 0) * p["se_factor"]
    ss_room = max(0, p["ss_wage_base"] - wages)
    se_tax = min(se_base, ss_room) * p["ss_rate"] * 2 + se_base * p["medicare_rate"] * 2 if se_base else 0
    half_se = se_tax / 2

    # Capital gains netting
    total = stg + ltg
    if total <= 0:
        ord_cap, pref = max(total, -f["capital_loss_limit"]), 0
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
    ss = min(wages, p["ss_wage_base"]) * p["ss_rate"]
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
        "federal_taxable_income": r(taxable), "federal_marginal_rate_pct": marginal(ord_t, f["brackets"][st]) * 100,
        "federal_income_tax": r(fed_income_tax), "ltcg_tax": r(lt_tax), "child_tax_credit_used": r(ctc_nonref + ctc_ref),
        "self_employment_tax": r(se_tax),
        "georgia_taxable_income": r(ga_taxable), "georgia_tax": r(ga_tax),
        "social_security_tax": r(ss), "medicare_tax": r(med + addl),
        "total_income_tax_fed_plus_ga": r(fed_income_tax + ga_tax),
        "total_all_taxes_incl_payroll": r(all_tax),
        "effective_income_tax_pct": pct(fed_income_tax + ga_tax),
        "effective_all_in_pct": pct(all_tax),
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
:root{--bg:#fff;--fg:#1a1a1a;--mut:#666;--card:#f5f5f3;--bd:#ddd;--ac:#0f6e56}
@media(prefers-color-scheme:dark){:root{--bg:#18181a;--fg:#eee;--mut:#9a9a9a;--card:#232326;--bd:#38383c;--ac:#4fc3a1}}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif}
main{max-width:880px;margin:0 auto;padding:20px}
h1{font-size:22px;margin:0 0 4px}p.s{color:var(--mut);margin:0 0 16px}
.g{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:10px}
label{display:block;font-size:12px;color:var(--mut)}
input,select,textarea{width:100%;box-sizing:border-box;padding:7px;border:1px solid var(--bd);border-radius:6px;background:var(--card);color:var(--fg)}
button{margin:14px 0;padding:10px 20px;border:0;border-radius:6px;background:var(--ac);color:#fff;font-size:15px;cursor:pointer}
table{width:100%;border-collapse:collapse}td{padding:6px 4px;border-bottom:1px solid var(--bd)}td:last-child{text-align:right;font-variant-numeric:tabular-nums}
.big{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin:12px 0}
.big div{background:var(--card);border-radius:8px;padding:12px}.big b{display:block;font-size:22px}
</style></head><body><main>
<h1>2026 Tax Estimator</h1><p class="s">Federal + Georgia. Estimate only, not tax advice.</p>
<div class="g" id="f"></div>
<details><summary>Advanced: override any config value (JSON)</summary>
<textarea id="ov" rows="5" placeholder='{"georgia":{"flat_rate":0.0474}}'></textarea></details>
<button onclick="run()">Calculate</button><div id="out"></div>
<script>
const F=[["status","Filing status","sel"],["wages","W-2 salary (before 401k)"],["pretax_401k","Pre-tax 401k contribution"],
["se_profit","Self-employment net profit"],["st_gains","Short-term capital gain/loss"],["lt_gains","Long-term capital gain/loss"],
["other_income","Other income"],["adjustments","Other above-the-line adjustments (HSA, student loan interest)"],
["itemized","Itemized deductions (if higher than standard)"],["kids","Qualifying children under 17"],["seniors","Taxpayers age 65+ (0-2)"],
["overtime","Qualified overtime premium pay"],["tips","Qualified tips"],["other_credits","Other nonrefundable credits"],
["ga_adjustments","Georgia other subtractions"],["fed_withheld","Federal tax withheld"],["ga_withheld","Georgia tax withheld"],["estimated_paid","Estimated payments made"]];
document.getElementById("f").innerHTML=F.map(([k,l,t])=>`<div><label>${l}</label>`+(t?`<select id="${k}"><option value="single">Single</option><option value="mfj">Married filing jointly</option><option value="hoh">Head of household</option><option value="mfs">Married filing separately</option></select>`:`<input id="${k}" type="number" step="any" value="0">`)+`</div>`).join("");
document.getElementById("wages").value=65000;
const $=id=>document.getElementById(id).value;
async function run(){const inputs={};F.forEach(([k])=>inputs[k]=$(k));let overrides={};
try{overrides=$("ov")?JSON.parse($("ov")):{}}catch(e){alert("Overrides JSON invalid");return}
const r=await(await fetch("/api/calc",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({inputs,overrides})})).json();
const m=v=>"$"+Number(v).toLocaleString(undefined,{maximumFractionDigits:0});
document.getElementById("out").innerHTML=`<div class="big"><div>Fed + GA income tax<b>${m(r.total_income_tax_fed_plus_ga)}</b>${r.effective_income_tax_pct}% of gross</div>
<div>All-in incl. payroll<b>${m(r.total_all_taxes_incl_payroll)}</b>${r.effective_all_in_pct}% of gross</div>
<div>Federal balance<b>${m(r.federal_balance_due_negative_is_refund)}</b>negative = refund</div>
<div>Georgia balance<b>${m(r.georgia_balance_due_negative_is_refund)}</b>negative = refund</div></div>
<table>${Object.entries(r).map(([k,v])=>`<tr><td>${k.replace(/_/g," ")}</td><td>${typeof v==="number"&&!k.includes("pct")?m(v):v}</td></tr>`).join("")}</table>`}
run();
</script></main></body></html>"""


@app.get("/")
def home():
    return render_template_string(PAGE)


if __name__ == "__main__":
    app.run(debug=True)
