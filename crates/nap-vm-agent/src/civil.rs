//! Unix milliseconds to UTC calendar fields (for `SetSystemTime`).

#[derive(Debug, PartialEq, Eq)]
pub struct Civil {
    pub year: u16,
    pub month: u16,
    /// 0 = Sunday.
    pub weekday: u16,
    pub day: u16,
    pub hour: u16,
    pub minute: u16,
    pub second: u16,
    pub millis: u16,
}

/// Days-from-civil inverse (Howard Hinnant's algorithm). Years past 65535 wrap; not a real case.
pub fn from_unix_ms(ms: u64) -> Civil {
    let secs = ms / 1000;
    let days = (secs / 86_400) as i64;
    let rem = secs % 86_400;
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = (doy - (153 * mp + 2) / 5 + 1) as u16;
    let month = if mp < 10 { mp + 3 } else { mp - 9 } as u16;
    let year = (yoe + era * 400 + i64::from(month <= 2)) as u16;
    Civil {
        year,
        month,
        weekday: ((days + 4) % 7) as u16,
        day,
        hour: (rem / 3600) as u16,
        minute: (rem % 3600 / 60) as u16,
        second: (rem % 60) as u16,
        millis: (ms % 1000) as u16,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn epoch_and_leap_day() {
        let c = from_unix_ms(0);
        assert_eq!((c.year, c.month, c.day, c.weekday), (1970, 1, 1, 4));
        // 2024-02-29 12:34:56.789 UTC, a Thursday.
        let c = from_unix_ms(1_709_210_096_789);
        assert_eq!(
            (
                c.year, c.month, c.day, c.weekday, c.hour, c.minute, c.second, c.millis
            ),
            (2024, 2, 29, 4, 12, 34, 56, 789)
        );
    }

    #[test]
    fn year_end() {
        // 2025-12-31 23:59:59 UTC.
        let c = from_unix_ms(1_767_225_599_000);
        assert_eq!((c.year, c.month, c.day, c.hour), (2025, 12, 31, 23));
    }
}
