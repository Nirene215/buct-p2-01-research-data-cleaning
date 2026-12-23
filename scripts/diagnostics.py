"""Post-deduplication QC. Aggregate tables are never a sample of individual records."""
import math
import warnings
from collections import Counter, defaultdict
from decimal import Decimal as D, localcontext
from functools import lru_cache

from values import _decimal, _outside


ROBUST = ("iqr15", "iqr3", "mad_z")
NUMERIC = ("number", "integer")
AGGREGATE = "汇总格可能使用不同的分母或重复覆盖相同对象，不能当作独立原始观测。"
UNTESTED = "工单未指定可比较、独立的观测组及诊断授权。"


def _require(ok, message):
    if not ok:
        raise ValueError("diagnostics: " + message)


def _number(x):
    try:
        return _decimal(x)
    except OverflowError as exc:
        raise ValueError("diagnostics: number too large") from exc


def _label(s):
    return isinstance(s, str) and bool(s.strip())


def validate_diagnostics(spec, scope):
    _require(scope in ("aggregate", "observations"), "unknown scope")
    allowed = {"source", "group_by", "min_n", "scale", "method", "action", "bounds", "tests", "lod",
               "exclude_missing"}
    _require(isinstance(spec, dict) and set(spec) <= allowed, "bad options")
    if not spec:
        return
    _require(scope == "observations", "observation options forbidden for aggregate tables")
    _require(_label(spec.get("source")), "cite the workorder for custom diagnostics")
    if "exclude_missing" in spec:
        reasons = spec["exclude_missing"]
        _require(isinstance(reasons, list) and reasons and all(map(_label, reasons)),
                 "exclude_missing requires explicit reasons")
    dims = spec.get("group_by", [])
    _require(isinstance(dims, list) and all(map(_label, dims)) and len(dims) == len(set(dims)),
             "group_by must list distinct canonical dimensions")
    _require(type(spec.get("tests", False)) is bool, "tests must be boolean")
    _require(type(spec.get("min_n", 8)) is int and spec.get("min_n", 8) >= 4, "min_n must be >= 4")
    method = spec.get("method", "iqr15")
    _require(method in ROBUST + ("bounds", "soft_range"), "unknown screening method")
    _require(spec.get("scale", "raw") in (("raw", "log") if method in ROBUST else ("raw",)),
             "limits use the original target scale")
    if "action" in spec:
        _require("method" in spec and spec["action"] in ("flag", "exclude", "cap"),
                 "action requires an explicit method and flag, exclude or cap")
    if method == "bounds" or spec.get("action") == "cap":
        b = spec.get("bounds")
        _require(isinstance(b, dict) and b and set(b) <= {"min", "max"}, "provide cap/selection bounds")
        limits = {k: _number(v) for k, v in b.items()}
        _require(len(limits) < 2 or limits["min"] < limits["max"], "bad interval")
    else:
        _require("bounds" not in spec, "unused bounds")
    if "lod" in spec:
        lod = spec["lod"]
        _require(isinstance(lod, dict) and set(lod) == {"reason", "formula", "limit"}
                 and _label(lod["reason"]) and lod["formula"] in ("LOD/2", "LOD/sqrt(2)")
                 and _number(lod["limit"]) > 0, "bad LOD scenario")


def _validate_metric(cfg, plan):
    spec, rule = cfg.get("diagnostics", {}), cfg["rule"]
    validate_diagnostics(spec, plan.get("scope", "aggregate"))
    if not spec:
        return
    kind = rule.get("kind", "number")
    _require(kind in NUMERIC, "observation diagnostics need a numeric metric")
    codes = {v for k in ("missing", "numeric_missing") for v in rule.get(k, {}).values()}
    codes.add(rule.get("missing", {}).get("", "blank"))
    _require(set(spec.get("exclude_missing", [])) <= codes, "unknown missing reason")
    _require(spec.get("method") != "soft_range" or "soft" in rule, "no soft range in dictionary")
    for src in plan["sources"]:
        _require(set(spec.get("group_by", [])) <= set(src["keys"]), "unknown grouping dimension")
    if spec.get("action") == "cap":
        for bound in spec["bounds"].values():
            x = _number(bound)
            _require(kind != "integer" or x == x.to_integral_value(), "fractional integer cap")
            _require(not _outside(x, rule.get("hard", {})), "cap violates hard range")
    if "lod" in spec:
        lod = spec["lod"]
        _require(lod["reason"] not in spec.get("exclude_missing", []), "LOD reason excluded by workorder")
        codes = [v for k in ("missing", "numeric_missing") for v in rule.get(k, {}).values()]
        _require(kind == "number" and lod["reason"] in codes and lod["reason"] != "blank"
                 and rule.get("missing", {}).get("") != lod["reason"],
                 "LOD needs a distinct dictionary code for censored measurements")
        _require(not _outside(_scenario_value(lod), rule.get("hard", {})), "LOD scenario outside hard limits")


def _usable(c):
    return c["decision"] == "keep" and c["state"] == "ok" and c["value"] is not None


def _counts(rows):
    reasons = Counter(f[8:] for c in rows for f in c["flags"] if f.startswith("missing:"))
    count = Counter(c["state"] for c in rows)
    flags = Counter(f for c in rows for f in c["flags"])
    return dict(n=len(rows), usable=sum(map(_usable, rows)), missing=count["missing"],
                invalid=count["invalid"], review=count["review"], missing_reasons=dict(reasons),
                hard_range=flags["hard_range"], soft_range=flags["soft_range"],
                qc_flag=flags["qc_flag"], qc_cap=flags["qc_cap"], qc_exclusion=flags["qc_exclusion"])


def _quartile(xs, i):
    # Type 7, sorted input. The index is (n-1)*i/4.
    j, r = divmod((len(xs)-1)*i, 4)
    return xs[j] if not r else xs[j] + (xs[j+1] - xs[j])*r/4


def _summary(xs):
    n = len(xs)
    return dict(n=n, mean=str(sum(xs)/n) if n else None, median=str(_quartile(xs, 2)) if n else None)


def _skew(xs):
    if len(xs) < 3 or xs[0] == xs[-1]:
        return None
    center = sum(x-xs[0] for x in xs)/len(xs)
    m2 = sum((x-xs[0]-center)**2 for x in xs)/len(xs)
    m3 = sum((x-xs[0]-center)**3 for x in xs)/len(xs)
    return str(m3/(m2*m2.sqrt())) if m2 else None


def _skip(reason):
    return dict(status="not_applicable", reason=reason)


def _screen(values, cohort, minimum):
    xs = sorted(values)
    if not xs:
        return _skip("无可比较的数值。")
    lo, mid, hi = (_quartile(xs, i) for i in (1, 2, 3))
    spread = hi-lo
    mad = _quartile(sorted(abs(x-mid) for x in xs), 2)
    data = dict(**_summary(xs), min=str(xs[0]), max=str(xs[-1]), skewness=_skew(xs),
                q1=str(lo), q3=str(hi), iqr=str(spread), mad=str(mad), min_n=minimum)
    for method, width in (("iqr15", spread*D("1.5")), ("iqr3", spread*3),
                          ("mad_z", mad*D("3.5")/D("0.6744897501960817"))):
        if len(xs) < minimum or not width:
            data[method] = _skip("组内数量不足。" if len(xs) < minimum else "离散度为零。")
            continue
        if width < max(abs(lo), abs(hi))*D("1e-30"):
            data[method] = _skip("离散度相对量级过小，暂停依赖舍入位置的筛查。")
            continue
        a, b = (mid-width, mid+width) if method == "mad_z" else (lo-width, hi+width)
        sample, n = [], 0
        for c, x in zip(cohort, values):
            if x < a or x > b:
                n += 1
                if n <= 5:
                    sample.append(c["uid"])
        data[method] = dict(min=str(a), max=str(b), count=n, example_uids=sample)
    return data


def _act(c, x, spec, limits, rule):
    action = spec["action"]
    info = dict(source=spec["source"], method=spec["method"], scale=spec.get("scale", "raw"),
                bounds=limits, action=action, before=c["value"], previous_state=c["state"],
                previous_reason=c["reason"])
    c["flags"].append("qc_flag")
    if action == "exclude":
        c.update(decision="exclude", reason="qc_exclusion")
        c["flags"].append("qc_exclusion")
    elif action == "cap" and _outside(x, spec["bounds"]):
        b = spec["bounds"]
        y = _number(b[_outside(x, b)])
        c["value"] = format(y, ".0f" if rule.get("kind") == "integer" else "f")
        c["flags"].append("qc_cap")
        info["cap_bounds"] = b
        if _outside(y, rule.get("soft", {})):
            c["state"] = "review"
            c["flags"].append("qc_cap_soft")
    else:
        c["state"] = "review"
        if action == "cap":
            info.update(action="flag_inside_cap_bounds", cap_bounds=spec["bounds"])
    info["after"] = c["value"]
    c["details"]["qc"] = info


def _scenario_value(lod):
    return _number(lod["limit"])/(2 if lod["formula"] == "LOD/2" else D(2).sqrt())


def _lod(rows, lod, after):
    disallowed = {"unit_unknown", "unit_missing", "unit_conflict"}
    reason = "missing:" + lod["reason"]
    count, preview = 0, []
    for c in rows:
        if (c["decision"] == "keep" and c["state"] == "missing" and reason in c["flags"]
                and not disallowed.intersection(c["flags"])):
            count += 1
            if count <= 5:
                preview.append(c["uid"])
    value = _scenario_value(lod)
    return dict(assumption_only=True, **lod, hypothetical_value=str(value), affected=count,
                example_uids=preview, **_summary(sorted(after + [value]*count)))


def _normality(xs):
    n = len(xs)
    if n < 3 or xs[0] == xs[-1]:
        return _skip("可用量小于 3 或值恒定。")
    center = sum(x-xs[0] for x in xs)/n
    sd = (sum((x-xs[0]-center)**2 for x in xs)/(n-1)).sqrt()
    z = [float((x-xs[0]-center)/sd) for x in xs]
    out = {}
    # Normal Anderson-Darling A², estimated mean and sample SD, no p-values.
    if n >= 5:
        try:
            def tail(t):
                return math.log(math.erfc(t/math.sqrt(2))/2)
            a = math.fsum((2*i+1)*(tail(-z[i])+tail(z[-1-i])) for i in range(n))
            out["anderson_a2"] = -n-a/n
        except ValueError:
            out["anderson_a2"] = _skip("极端尾部超出浮点对数的计算范围。")
    else:
        out["anderson_a2"] = _skip("本流程要求至少 5 个可用值。")
    if n > 5000:
        out["shapiro_w"] = _skip("超过 5000 个值，不抽样替代。")
    else:
        try:
            import scipy
            from scipy.stats import shapiro
            out["scipy_version"] = scipy.__version__
            with warnings.catch_warnings():
                warnings.simplefilter("error")
                w = float(shapiro(z)[0])
            out["shapiro_w"] = w if math.isfinite(w) else _skip("非有限结果。")
        except (ImportError, OSError, Warning, ValueError, ArithmeticError) as exc:
            out["shapiro_w"] = dict(status="unavailable", reason=type(exc).__name__)
    return out


def _dispersion(groups):
    if len(groups) < 2 or any(len(xs) < 2 for xs in groups):
        return _skip("需要至少两个可比较的组，每组至少两个可用值。")
    variances, centers, within, total, n = [], [], D(0), D(0), 0
    for xs in groups:
        size, med = len(xs), _quartile(xs, 2)
        mu = sum(x-xs[0] for x in xs)/size
        variances.append(sum((x-xs[0]-mu)**2 for x in xs)/(size-1))
        z = [abs(x-med) for x in xs]
        center = sum(z)/size
        centers.append((size, center))
        within += sum((x-center)**2 for x in z)
        total += sum(z)
        n += size
    k = len(groups)
    between = sum(size*(center-total/n)**2 for size, center in centers)
    return dict(n=n, groups=k, sample_variances=[str(v) for v in variances],
                variance_ratio=str(max(variances)/min(variances)) if min(variances) else _skip("最小方差为零。"),
                levene_median_w=str((n-k)*between/((k-1)*within)) if within else _skip("组内绝对偏差无变异。"))


def _observe(rows, cfg):
    rule, spec = cfg["rule"], cfg.get("diagnostics", {})
    minimum = spec.get("min_n", 8)
    method, scale = spec.get("method", "iqr15"), spec.get("scale", "raw")
    comparable = [c for c in rows if c["value"] is not None and
                  (c["state"] == "ok" or "soft_range" in c["flags"])]
    before = _summary(sorted(D(c["value"]) for c in comparable))
    cohort = [c for c in comparable if c["decision"] == "keep"]
    raw = [D(c["value"]) for c in cohort]
    dist = dict(raw=_screen(raw, cohort, minimum))
    logged = []
    if raw and min(raw) > 0:
        ln = lru_cache(maxsize=1024)(lambda x: x.ln())
        logged = [ln(x) for x in raw]
        dist["log"] = _screen(logged, cohort, minimum)
    else:
        dist["log"] = _skip("数列为空或含非正值，不加常数、不删零。")
    suggest = "保留目标量纲。"
    if len(raw) >= minimum and logged and dist["raw"]["skewness"] is not None:
        skew = D(dist["raw"]["skewness"])
        changed = dist["log"]["skewness"]
        if skew > 1 and changed is not None and abs(D(changed)) < skew:
            suggest = "正值右偏且对数后绝对偏度下降，可并列查看对数轴，保留原量纲结果。"
    if method in ROBUST:
        threshold = dist[scale].get(method, dist[scale])
        limits = {k: threshold[k] for k in ("min", "max")} if "count" in threshold else {}
    else:
        limits = spec["bounds"] if method == "bounds" else rule["soft"]
    select = dict(method=method, scale=scale, bounds=limits, action=spec.get("action", "diagnose_only"),
                  source=spec.get("source", "exploratory"), example_uids=[])
    if not limits:
        select.update(_skip(threshold["reason"]))
    elif method in ROBUST:
        lower, upper = D(limits["min"]), D(limits["max"])
    hits, without = 0, []
    for i, (c, x) in enumerate(zip(cohort, raw)):
        if method in ROBUST:
            hit = bool(limits) and not lower <= (logged[i] if scale == "log" else x) <= upper
        else:
            hit = _outside(x, limits)
        if hit:
            hits += 1
            if hits <= 5:
                select["example_uids"].append(c["uid"])
            if "action" in spec:
                _act(c, x, spec, limits, rule)
        if not hit and "soft_range" not in c["flags"]:
            without.append(x)
    select["count"] = hits if limits else None
    after = sorted(D(c["value"]) for c in rows if _usable(c))
    sensitivity = dict(pre_resolution=before, with_candidates=_summary(sorted(raw)),
                       without_candidates=_summary(sorted(without)), final_usable=_summary(after),
                       delta_n=len(after)-len(raw))
    if "lod" in spec:
        sensitivity["lod_scenario"] = _lod(rows, spec["lod"], after)
    return dict(n=len(rows), distribution=dist, suggested_transform=suggest, screening=select,
                sensitivity=sensitivity), after


def _chart(scope, kind, n):
    if not n:
        return dict(recommend="字段问题计数条形图", avoid="没有可用值，不能绘制观测分布。")
    if kind == "text":
        return dict(recommend="类别频数条形图，标明缺失数。", avoid="无序标签不连线。")
    if kind in ("date", "datetime"):
        return dict(recommend="统一时间基准后展示各时间段记录数。", avoid="时间间隔不等时避免等距类别轴。")
    if scope == "aggregate":
        return dict(recommend="按来源和分母分面，用点图核对同量纲的已发表值。",
                    avoid="不画个体直方图、拟合曲线或虚构误差线。")
    return dict(recommend=("按可比组绘制全部散点，标出待审值，显示小样本细节。" if n < 20 else
                           "按组叠加箱线图和散点，区分原值、候选异常及处理后值。"),
                avoid="只画均值柱会掩盖偏态和极端值。")


def process(plan, cells):
    """Run once after resolve and before annotate. Results are ordinary JSON objects."""
    scope, metrics = plan.get("scope", "aggregate"), plan["metrics"]
    validate_diagnostics({}, scope)
    for cfg in metrics.values():
        _validate_metric(cfg, plan)
    indexed = defaultdict(list)
    for c in cells:
        indexed[c["metric"]].append(c)
    def document():
        return dict(case_id=plan["case_id"], scope=scope, metrics={})
    ready, assumptions, charts = document(), document(), document()
    ready["decision_matrix"] = dict(
        missing="按原因置空。未检出与真零分开，敏感性情景不回写。",
        invalid="硬限或解析失败置空，核查原文、仪器及单位记录。",
        soft_range="保留值待审。仅凭分布不能断定加样差错或真实高值。",
        duplicates="先执行真实键裁决。未决冲突不参与分布筛查。",
        qc="仅在观测工单有明确指令时标记、排除或按目标量纲盖帽。")
    assumptions["basis"] = "只报告最终可用观测的描述性诊断统计量，独立性须由采集设计确认。"
    with localcontext() as ctx:
        ctx.prec = 36
        for name in dict.fromkeys([*metrics, *indexed]):
            rows, cfg = indexed[name], metrics.get(name)
            kind = cfg["rule"].get("kind", "number") if cfg else "unknown"
            spec = cfg.get("diagnostics", {}) if cfg else {}
            record = dict(kind=kind, unit=cfg["rule"].get("target", "") if cfg else "",
                          rule_source=cfg["source"] if cfg else None, before=_counts(rows))
            if kind in NUMERIC:
                record["before"]["zero"] = sum(c["value"] is not None and D(c["value"]) == 0
                                                for c in rows)
            if "exclude_missing" in spec:
                reasons = {"missing:" + s for s in spec["exclude_missing"]}
                for c in rows:
                    if c["decision"] == "keep" and c["state"] == "missing" and reasons.intersection(c["flags"]):
                        c["details"]["qc"] = dict(source=spec["source"], action="exclude_missing",
                                                  previous_reason=c["reason"], before=None, after=None)
                        c.update(decision="exclude", reason="qc_exclusion")
                        c["flags"].append("qc_exclusion")
            if scope == "aggregate" or kind not in NUMERIC:
                reason = AGGREGATE if scope == "aggregate" else "非数值或指标未识别。"
                record["distribution"] = record["sensitivity"] = _skip(reason)
                checks = _skip(reason)
            else:
                dims = spec.get("group_by", [])
                grouped = defaultdict(list)
                for c in rows:
                    grouped[tuple(c["key"][d] for d in dims)].append(c)
                record.update(group_by=dims, groups=[])
                checks = dict(groups=[]) if spec.get("tests") else _skip(UNTESTED)
                samples = []
                for key, subset in grouped.items():
                    group, after = _observe(subset, cfg)
                    group["key"] = dict(zip(dims, key))
                    record["groups"].append(group)
                    if spec.get("tests"):
                        samples.append(after)
                        checks["groups"].append(dict(key=group["key"], n=len(after), **_normality(after)))
                if spec.get("tests"):
                    checks["between_groups"] = _dispersion(samples)
                if not rows:
                    record["distribution"] = checks = _skip("无输入记录。")
            retained = [c for c in rows if c["decision"] != "exclude"]
            record.update(retained=_counts(retained), excluded=len(rows)-len(retained))
            if kind in NUMERIC:
                record["retained"]["zero"] = sum(c["value"] is not None and D(c["value"]) == 0
                                                  for c in retained)
                record["qc_excluded"] = sum(c["reason"] == "qc_exclusion" for c in rows)
            ready["metrics"][name] = record
            assumptions["metrics"][name] = checks
            n = record["retained"]["usable"]
            charts["metrics"][name] = dict(kind=kind, usable=n, **_chart(scope, kind, n))
    return {"analysis_readiness.json": ready, "assumption_checks.json": assumptions,
            "chart_choices.json": charts}
