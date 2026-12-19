//! 数字格式化，口径与前端 `apps/web/src/lib/format.ts` 的 `fmtTokens` 逐值一致
//! （用例直接抄自 `format.test.ts`），保证面板与主窗口显示同一个数。

/// 0 → "0"；<1000 取整；k / M / B；≥100 不带小数，否则两位小数并去掉尾零。
pub(crate) fn fmt_tokens(n: f64) -> String {
    if !n.is_finite() {
        return "0".to_string();
    }
    let abs = n.abs();
    if abs < 1000.0 {
        // JS Math.round：.5 向正无穷取整（−0.5 → −0 → "0"）。
        return format!("{}", js_round(n));
    }
    const UNITS: [(f64, &str); 3] = [(1e9, "B"), (1e6, "M"), (1e3, "k")];
    for (scale, suffix) in UNITS {
        if abs >= scale {
            let v = n / scale;
            let s = if v >= 100.0 {
                format!("{:.0}", v)
            } else {
                let mut t = format!("{:.2}", v);
                // 去掉尾部 0，再去掉孤立的 ".";
                while t.ends_with('0') {
                    t.pop();
                }
                if t.ends_with('.') {
                    t.pop();
                }
                t
            };
            return format!("{s}{suffix}");
        }
    }
    format!("{n}")
}

/// JS `Math.round`：half away from zero for positives, half toward +∞ overall
/// (only observable at exactly .5 on negatives: Math.round(-0.5) === -0).
fn js_round(n: f64) -> f64 {
    let r = (n + 0.5).floor();
    if r == 0.0 {
        0.0
    } else {
        r
    }
}

/// 千分位分组（`52796 → "52,796"`），locale 无关。
pub(crate) fn thousands(n: u64) -> String {
    let digits = n.to_string();
    let mut out = String::with_capacity(digits.len() + digits.len() / 3);
    for (i, ch) in digits.chars().enumerate() {
        if i > 0 && (digits.len() - i) % 3 == 0 {
            out.push(',');
        }
        out.push(ch);
    }
    out
}

/// 百分比，两位小数（`0.9632 → "96.32%"`）。P2 用量页签使用。
#[allow(dead_code)]
pub(crate) fn percent(ratio: f64) -> String {
    if !ratio.is_finite() {
        return "0.00%".to_string();
    }
    format!("{:.2}%", ratio * 100.0)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn l1_7_matches_frontend_fmt_tokens_cases() {
        for (input, want) in [
            (0.0, "0"),
            (950.0, "950"),
            (999.0, "999"),
            (1000.0, "1k"),
            (12_400.0, "12.4k"),
            (999_999.0, "1000k"),
            (1_000_000.0, "1M"),
            (1_250_000.0, "1.25M"),
            (150_000_000.0, "150M"),
            (3_000_000_000.0, "3B"),
            (1_500_000_000.0, "1.5B"),
            (12_000.0, "12k"),
            (2_000_000.0, "2M"),
            (-500.0, "-500"),
        ] {
            assert_eq!(fmt_tokens(input), want, "input {input}");
        }
    }

    #[test]
    fn l1_7b_real_values_from_this_machine() {
        assert_eq!(fmt_tokens(10_058_001_218.0), "10.06B");
        assert_eq!(fmt_tokens(30_436_909.0), "30.44M");
        assert_eq!(fmt_tokens(1_047_116_318.0), "1.05B");
    }

    #[test]
    fn l1_7c_non_finite_is_zero_like_frontend() {
        assert_eq!(fmt_tokens(f64::NAN), "0");
        assert_eq!(fmt_tokens(f64::INFINITY), "0");
        assert_eq!(fmt_tokens(f64::NEG_INFINITY), "0");
    }

    #[test]
    fn l1_8_thousands_separators() {
        assert_eq!(thousands(0), "0");
        assert_eq!(thousands(999), "999");
        assert_eq!(thousands(1_000), "1,000");
        assert_eq!(thousands(52_796), "52,796");
        assert_eq!(thousands(1_234_567_890), "1,234,567,890");
    }

    #[test]
    fn l1_9_percent() {
        assert_eq!(percent(0.9632), "96.32%");
        assert_eq!(percent(0.0), "0.00%");
        assert_eq!(percent(1.0), "100.00%");
        assert_eq!(percent(f64::NAN), "0.00%");
    }
}
