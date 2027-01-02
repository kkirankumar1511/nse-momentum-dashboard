# NIFTY 500 momentum portfolio: spec and test plan

Written 27 Dec 2026, before any result was seen. Branch `feature/n500-momentum`
(local only). Research and paper trading first; the live F&O strategy is not
touched.

## Aim

A 10-20 stock delivery portfolio of liquid, fundamentally sound NIFTY 500
momentum stocks. Better return than the live F&O strategy after costs, without
a deeper fall. It keeps the honesty fix of 7 Dec 2026: on any past day only
stocks that were in the list on that day can be bought.

## Data

| Item | Source | Point in time? |
|---|---|---|
| Membership | NSE monthly NIFTY 500 constituent PDFs (from Jan 2014 to Mar 2022), then archived official CSVs per half-year; Apr 2024 and Oct 2024 rebuilt from NSE change notices | Yes. Rebuilt list matched 494 of 500 on the official June 2025 list |
| Prices | Kite adjusted daily candles; delisted stocks from NSE bhavcopy | Yes |
| Fundamentals | NSE XBRL annual filings with their filing date | Yes, from May 2019 only |

## What institutions do (basis for the arms)

- NSE Nifty500 Momentum 50 and Nifty200 Momentum 30: score = average z-score of
  6-month and 12-month return divided by 1-year volatility; weight = free-float
  market cap x score, capped at 5%; review in June and December; rank buffer
  (enter in the top half of the target count, leave beyond 1.5x) to cut
  turnover; drops the bottom 10% by turnover and stocks that hit circuits on
  20% or more of days.
- NSE Multicap Momentum Quality 50: adds ROE, debt/equity and EPS growth
  variability.
- Academic work on scaling exposure by volatility reports smaller crashes; the
  gain after 2010 is smaller.

Yardstick: Nifty500 Momentum 50, total return, by NSE: 2018 -10.7, 2019 +8.6,
2020 +21.0, 2021 +78.9, 2022 -7.6, 2023 +47.7, 2024 +27.2, 2025 -7.6. Ten years
to Feb 2026: 20.8% a year. Worst fall since 2005: -70%. A result far above this
is a warning sign, not a success.

## Rules under test

Fixed: member of NIFTY 500 that day; 1 year of history; price >= Rs 20; 60-day
median turnover >= Rs 10 crore; cost 0.20% per side; close-to-close, no
leverage; idle cash earns nothing.

| Part | Options |
|---|---|
| Score | E = existing live score; M = NSE 6m/12m risk-adjusted; MQ = M plus quality |
| Fundamentals | off; score >= 50 (a stock with no score is not eligible, from Jun 2019) |
| Positions | 10, 15, 20 |
| Weights | equal; market cap x score, capped; inverse volatility |
| Rebalance | weekly; monthly |
| Keep a holding | until rank > 2 x positions, or it leaves the index, or closes below its 200-day average |
| Weak market | none; sell all while NIFTY MIDCAP 150 < 100-day average |
| Stop | none; 4 x ATR trailing |

## Test order

1. Rebuild the live baseline exactly, then build the new engine and check it
   against a hand calculation.
2. **Choose** on 2018-2022: one option at a time first, then combine only
   options that helped on their own.
3. **Check** at most 3 finalists on 2023-2026.
4. **Final unseen test** on 2014-2017, once, price rules only (no fundamentals
   exist). Nobody has tested anything on those years.
5. Every number is the middle of 11 runs (full list and ten random 10% stock
   removals).

## Pass bar

- Steps 2 and 3: CAGR above the live F&O strategy and drawdown no deeper
  (live: 5.5 / -38.3 in 2018-21, 7.5 / -25.6 in 2022-26).
- Step 4: beats the NIFTY 500 on CAGR, with a drawdown no more than 5 points
  deeper.
- Neighbouring settings must also work.
- Otherwise: report as failed.

Then paper trading. Production only after the user approves it.

## Finalist rule (fixed 27 Dec 2026, after the single-option tests, before any combination was run)

Grid on 2018-2022: weekly rebalance; positions 15 / 20; weights equal / mcap x score;
protection none / weak exit / 4xATR stop / quality score (MQ) / fundamentals >= 50 /
fundamentals + weak exit. Weekly, 15 positions and mcap x score each improved both return and
drawdown alone; the others improved drawdown only. Median of 11 runs decides.

1. Finalist A: highest CAGR with drawdown no deeper than 35%.
2. Finalist B: highest CAGR / drawdown ratio (next best if it is the same as A).
3. Finalist C: best CAGR / drawdown ratio among versions with the fundamentals filter
   (the user asked for fundamentally solid stocks).

Only these three are run on 2023-2026.

## Sector test (rule fixed 31 Dec 2026, before running)

Base: monthly picks, weekly weak check, 20 positions, mcap x score, fundamentals >= 65
(user's choice). Sector score = 0-100 rank of the sector's median momentum score among
NSE's industry groups on that day. Arms: minimum 25 / 50 / 65 / 75; minimum 50 / 65 for
new buys only; 25% of the ranking; at most 5 or 4 holdings per sector.
Accept only if, in both 2018-21 and 2022-26, one of CAGR / drawdown is better in at least
8 of 11 paired runs and the median of the other is not worse by more than 1 point. 2014-17 is run without
the fundamentals filter as a direction check. All these years are already used, so an
accepted arm is a candidate for paper trading, not proof.

## Trailing stop test (rule fixed 31 Dec 2026, before running)

One arm only: 4 x ATR below the highest close since entry, checked at each close, on the
sector-test base (fundamentals >= 65). Same accept rule as the sector test. A stopped stock
can be bought again at the next monthly selection.

## 52-week-high and all-time-high test (rule fixed 31 Dec 2026, before running)

Base: fundamentals >= 65 with the 4 x ATR stop. New buys must be within 5 / 10 / 15% of the
52-week high, or within 5 / 10 / 15% of the all-time high (price data starts in 2012); plus
closeness to the 52-week high as 25% of the ranking. A stock near its all-time high is also near its
52-week high, so "both" is the same as the all-time-high arm. Same accept rule as the sector test.

## Two-index market score (rule fixed 31 Dec 2026, before running)

Base: fundamentals >= 65, 4 x ATR stop, buys within 15% of the 52-week high, Midcap 150 check.
Each index is "strong" when above its own 100-day average (no other length tried). Market score =
weight of the strong indices; share invested = score. Arms: NIFTY 50 / Midcap 150 weights 30/70,
50/50, 70/30; NIFTY 50 only; cash only when both are weak; cash when either is weak. Same accept rule.

## Nifty Next 50 + Midcap 150 market score (rule fixed 31 Dec 2026, before running)

Same test as the NIFTY 50 + Midcap 150 score, with Nifty Next 50 in place of NIFTY 50. Same
100-day average and accept rule. Weights are Next 50 / Midcap 150.

## SIP use and comparison with mutual funds (fixed 31 Dec 2026, before any result)

- **Strategy side:** 30/70 rules unchanged. Fills at the next open, 0.20% cost per side, median of the 11 runs. No dividends are credited (fund NAVs include them), cash earns 0%.
- **Instalment:** same amount on the first trading day of each month, for the strategy and for every fund. Funds are bought at that day's NAV, Direct plan, Growth option.
- **Two ways to use an instalment:** (A) existing 25% drift rule only; (B) also top up kept holdings to their target. B is used unless it is worse than A in both 2018-21 and 2022-26.
- **Funds compared:** every Direct Growth scheme in Flexi Cap, Multi Cap, Large & Mid Cap, Mid Cap, Small Cap, Focused, Value/Contra and ELSS that has NAVs over the whole window, including schemes closed later. Also momentum index funds and plain index funds. Category median and rank are the test; naming winners afterwards is hindsight.
- **Measures:** SIP XIRR from Jan 2018, all rolling 3-year and 5-year SIPs (monthly starts), worst fall of the unit value, and XIRR after tax. Tax: 20% short term, 12.5% long term above Rs 1.25 lakh a year, plus 4% cess, today's rates for all years; the strategy pays each March, a fund pays only on the final sale.
- **Beats funds** means: above the category median after tax, over the full window, in at least 5 of the 8 active categories, and in more than half of the rolling 5-year SIPs against the pooled median fund.
- **Smallest workable amount:** whole shares at the price seen that day, plus Rs 16 per stock sold per day. Workable means within 1.5 points of the fractional-share XIRR.

### Selection-day check for SIP (added 31 Dec 2026 after month-end 22.7% vs 17.9% ten days later was seen)

Selection 0 / 5 / 10 / 15 trading days after month end at the same 0.20% cost. The planning number is the
average of the four, not the best. "Split" = a quarter of the money in each, never moved between them.
No day is chosen from this test.

## Real money: automatic orders and added money (31 Dec 2026)

- **Orders:** the job `momentum_500_orders` (09:17) places the day's orders after the Zerodha login, until 3 pm. Only today's orders and orders that fell short in the last 7 days are placed, never more than their size, and only where the real quantity equals the tradebook. Anything else (split, bonus, trade by hand, a buy above 15% of the portfolio) is reported for a check by hand.
- **Added money:** any amount, any day. Each evening, cash in Zerodha that the strategy's own orders do not explain (Rs 500 or more) counts as added from the next trading day. It is invested at the next monthly selection, or at the entry after a cash period. This is the rule the instalment backtest used; investing on arrival was not tested.
- **Money taken out:** counted after it is missing for 3 evenings, because sale money can arrive a day late.
- **Spare cash** goes to the cash fund, except on days before possible buying, because units bought today cannot pay for buys tomorrow.

## Top-down test: monthly and weekly (rule fixed 31 Dec 2026, before running)

Base: the live 30/70 rules with fills at the next open. Only finished months and weeks are used. Averages are fixed at
10 months and 20 weeks, no other length tried. Sector = equal-weight index of the NIFTY 500 members of each NSE industry
group on that day (5 or more members, otherwise no filter).

| Level | Arms |
|---|---|
| Market | T1 monthly trend (index above its 10-month average) replaces the 100-day check; T2 both needed; T3 half weight each |
| Sector, new buys only | S1 sector above its 10-month average; S2 sector stronger than the market (ratio above its 20-week average); S3 both |
| Sector weight, as funds do | S4 no exclusion; size x 1.5 for the strongest third of sectors by 6m/12m return, x 0.5 for the weakest third |
| Stock, new buys only | K1 month close above 10-month average; K2 week close above a rising 20-week average; K3 both |
| Full stack | F1 = T2 + S3 + K3; F2 = T3 + S4 + K3 |

Accept only if (a) in both 2018-21 and 2022-26 one of CAGR / drawdown is better in at least 8 of 11 paired runs and the
median of the other is not worse by more than 1 point, (b) 2014-17 without fundamentals is not worse on both, and (c) it
still holds when the monthly selection is made 10 trading days later. About 60 versions were tried on these years
already, so an accepted arm is a candidate for paper trading only.

### Result: no arm passed (31 Dec 2026)
Market T1 10-month average replaces 100-day, T2 both, T3 half each. Sector (new buys) S1 above 10-month average, S2 stronger than market
over 20 weeks, S3 both; S4 size x1.5 / x0.5 by sector strength. Stock (new buys) K1 above 10-month, K2 above rising 20-week, K3 both.
F1 = T2+S3+K3, F2 = T3+S4+K3. Median of 11 runs, CAGR / drawdown.
| | 2018-21 | 2022-26 | 2014-17 (no fund filter) |
|---|---|---|---|
| base | 16.5/-13.5 | 20.4/-14.1 | 19.9/-21.6 |
| T1 | 8.9/-25.6 | 13.3/-18.4 | 19.0/-19.2 |
| T2 | 9.8/-22.4 | 14.8/-18.4 | 18.7/-21.8 |
| T3 | 12.8/-16.3 | 17.5/-14.0 | 18.8/-19.8 |
| S1 | 16.9/-11.3 | 18.8/-14.1 | 18.5/-21.5 |
| S2 | 15.1/-10.7 | 18.8/-17.8 | 19.6/-20.4 |
| S3 | 17.2/-10.3 | 15.8/-17.5 | 18.5/-22.0 |
| S4 | 15.3/-12.3 | 20.2/-14.5 | 18.5/-23.2 |
| K1 | 17.3/-12.6 | 20.2/-14.1 | 19.1/-21.7 |
| K2 | 17.1/-12.7 | 20.1/-14.1 | 20.0/-20.8 |
| K3 | 17.4/-12.3 | 19.9/-14.1 | 19.6/-21.1 |
| F1 | 10.9/-18.8 | 11.9/-22.8 | 18.8/-19.9 |
| F2 | 12.7/-14.9 | 16.5/-14.6 | 17.6/-21.6 |
Why: 99% / 98% of the base's buys already pass the monthly / weekly stock check; monthly market checks react late. Look-ahead check: 0
differences. The 10-days-later step was skipped because no arm passed step (a). Do not retest these ideas.

## Separate thematic (sector) portfolio - plan written 1 Jan 2027, before any result

Question: does choosing sectors top-down, from the economy and/or sector trends, earn enough to
deserve its own money beside the 30/70 strategy? Research only.

Build: 4 sectors (NSE industry groups, NIFTY 500 members of that day, at least 4 eligible stocks),
5 stocks each, equal money. Monthly selection at the month-end close, filled next open, 0.20% a side.
A held sector stays while ranked in the top 6. Stocks: traded value >= Rs 10 crore, price >= Rs 20,
fundamentals >= 65 (off in 2014-17). Stock choice: L = largest companies, M = best momentum score.

Sector signal:
- EQ: every eligible sector (control)
- MOM: 6m + 12m sector return
- MOMW: MOM, only sectors above their 20-week average relative to the market
- MAC: fixed economic playbook. 6-month changes in copper (growth), India 10-year yield, Brent and
  USDINR, each divided by its own past 5-year deviation, times a sign per sector set in advance
- LRN: the same four inputs, sector effect learned only from earlier months (2018 onwards)
- BOTH: average rank of MOM and MAC
Each with money always invested, and with the 30/70 market switch. Monthly economic averages are
used one month late.

Pass, all required (median of full list + ten 10% removals):
1. CAGR at least 3 points above the NIFTY 500 price index, and above EQ of the same build, in every period tested
2. Over 2018-26 beats at least 90% of 200 runs with sector names shuffled
3. Drawdown no deeper than 25% in every period
4. 70% strategy + 30% thematic: CAGR and drawdown each no more than 0.5 point worse than the
   strategy alone in 2018-21 and 2022-26
Survivors only: selection 10 days later must still satisfy 1 and 3. These years have been used many
times, so a pass earns paper trading, not money.

### Results (1 Jan 2027) - NO VERSION PASSED (22 tested)
Always invested, M stocks, CAGR/drawdown, 2014-17; 2018-21; 2022-26 (price only, no dividends, before tax):
strategy 20.8/-22.7; 17.0/-14.2; 21.9/-13.9. NIFTY 500 17.9/-20.8; 12.3/-38.3; 9.3/-18.8.
EQ 23.1/-26.8; 14.3/-42.1; 13.7/-24.8. MOM 23.2/-29.2; 18.7/-38.8; 21.0/-30.6.
**MOMW 26.1/-35.0; 22.5/-19.1; 19.8/-34.1.** MAC 26.9/-29.8; 15.0/-48.9; 8.0/-32.5.
LRN (2018 on) 16.2/-36.2; 10.7/-29.1. BOTH 21.4/-29.3; 16.8/-33.4; 16.7/-35.1.
- Shuffled sector names 2018-26: MOM beats 99%, MOMW 98% (real effect); MAC 20%, LRN 48% (no effect).
- MOMW meets conditions 1 and 2, fails 3 (fall 35%) and 4 (blend fall -18.5 vs -13.9 in 2022-26).
- The market switch made sector versions worse in most cases.
- After the fact, not part of the test: MOMW (full list) selected 0/5/10/15 days later: 2018-21 23.0/15.8/15.6/23.4,
  2022-26 19.7/16.1/16.9/13.8 with falls of 33-43%. Straight 2018-26, strategy 19.2/-18.0; with 10% MOMW 19.6/-17.1,
  20% 19.8/-16.5, 30% 20.1/-18.5. Monthly correlation 0.60.
Only MOMW/M always invested is worth paper trading; no money. Scripts: theme.py, theme2.py (skill scripts folder).

## Multibagger picks from mid and small caps (1 Jan 2027) - research only
NIFTY 500 members of the day outside about the 100 largest; quarterly entries, top 10, buy and hold, price only, no costs.
Multibagger = 3x in 3 years. Rule set before results: higher multibagger rate, lower loss rate and higher average than all
stocks in both 2020-21 and 2022-23 entries. MC data is FREE-FLOAT market cap: never use it for PE (use price / EPS).
Multi % / loss %: all stocks 22/17 then 11/33. Low PE 50/10 then 28/28 (only recipe to pass; no edge in 2024 entries, 2y).
CAN SLIM (profit +25%, ROE 15, within 15% of high, above 200 EMA) 17/17 vs 11/33 in 2023 entries; 2024 entries 2y loss 38 vs 59.
Quality growth + uptrend 10/7. Coffee Can, QGLP, Magic Formula, Yartseva: no edge (ROE recipes testable from mid 2023 only).
Breakout above a 2y+ old peak: 13/25 then 8/30, 2014-18 3/58: no edge alone, with volume or with growth.
Top 5 CAN SLIM vs NIFTY 500 over 2 years, entries Jun 2023-Dec 2024: ahead in 6 of 7 (overlapping, short history).
Shortlist 24 Dec 2026 (recipe + last two quarters + cash flow + D/E < 1 + trailing PE < 50, filter chosen after seeing data):
ACE, EMCURE, KALYANKJIL, PRIVISCL, CEMPRO, APARINDS. Breakout watch: CUB. Scripts: multi.py, multi2.py, today3.py.

### Exits and daily multi-year breakout test (1 Jan 2027)
Exits on CAN SLIM / quality growth picks (multi_exit.py): every price stop lowered the average gain in all 4 periods; "sell when
yearly profit falls >10%" matched holding in 3 of 4. Money after an exit earned 0%.
Breakout (brk.py): close above a peak 2y+ old, bought next open, 309 events 2014-26, vs average mid/small cap bought the same day.
1 year: 1.02 v 1.04 (2014-18), 1.39 v 1.28 (2019-21), 1.43 v 1.35 (2022-23), 1.02 v 1.03 (2024-26). 3 years: 1.11 v 1.13, 2.00 v 2.25, 1.54 v 1.64.
Volume 2x/4x, strong market, profit +15%, shallow base: no consistent gain. Base 5y+: 1.53 v 1.35, 1.70 v 1.48, 0.99 v 1.06 over 1 year, but
only 10/24/20 events. Price exits lowered the average and raised the loss rate. No version beat the average stock in every period.

## Breakout + solid fundamentals portfolio - plan written 1 Jan 2027, before any result
NIFTY 500 members of the day, Rs 10 crore+ traded, price Rs 20+. Breakout: first close in 3 months above a peak at least
1, 2 or 3 years old (looking back up to 10 years). Eligible for 21 trading days while 0-15% above that peak. 10 equal slots, bought
next open, best fundamental score first, 0.20% a side, idle money at 0%.
Fundamentals: none / score >= 65 / score >= 65 and yearly profit growth >= 15%, as known that day. Mid 2019 on, when filings start.
Exit: after 1 year / after 3 years or yearly profit down 10%+ / close 5% below 200-day average / 4xATR trailing stop.
Pass (36 versions), all required, median of full list + ten 10% removals: (1) CAGR at least 3 points above NIFTY 500 in both Jul 2019-2021 and
2022-26; (2) fall no deeper than 25% in both; (3) Jul 2019-26 CAGR beats 90% of 100 runs that buy random stocks with the same
fundamentals on the same days with the same exit; (4) at least half the versions one step away also meet 1 and 2.

Results of the 36: only "peak 2y+, score >= 65, exit after 1 year" met 1-3 (25.2/-8.3; 17.5/-14.5; beats 99% of random), but 1 of 7
neighbours met 1 and 2, so it FAILS condition 4.

### Second round, the user's rules - plan written before any result
Max 10 stocks, score >= 65, above 200-day average. Base R6: at least 126 days without a close above the range, range high/low no wider
than 40%, breakout is also a 1-year high. Base B2: peak 2y+ old as before. Filters on the breakout day: none; volume 1.5x and 2x the
50-day average; V15A = 1.5x and accumulation score 2+ of 3 (up-day volume 1.25x down-day volume over 50 days; Chaikin money flow
over 50 days above 0.05; last 10 days' range under 40% of the base range and volume below average before the breakout), highest score bought first;
V15D = 1.5x and delivery value up (20 days 1.2x the previous 100, breakout day 1.5x; data from Jun 2021, so 2022-26 only); M = also market score
0.7+ for new buys. Exits: 1 year; 200-day; 4xATR; 8% stop + 1 year. 56 versions, same pass conditions, 92 versions tried in all.

### Breakout + fundamentals portfolio, results (1 Jan 2027)
Jul 2019-21; 2022-26. NIFTY 500 19.0/-38.3; 9.3/-18.8. Momentum 500 30.9/-10.4; 21.9/-13.9.
User's 6-month range, volume 1.5x, 1 year hold: 18.0/-11.3; 10.9/-27.6. With accumulation 13.2/-8.5; 9.9/-25.6. With healthy market 17.4/-9.9;
16.8/-19.6. With delivery (2022-26) 18.4/-19.9. None of the 28 R6 versions met conditions 1 and 2.
**Peak 2y+, score >= 65, volume 1.5x, sell after 1 year: 22.2/-8.4; 20.1/-13.3, beats 100% of random, 46-65% invested.** Without the
score (no volume filter) 32.8/-33.8; 4.5/-27.8. Volume 2x, accumulation, 8% stop and ATR stop lowered the return.
Condition 4: with no volume filter 4 of 8 neighbours (ok), with volume 1.5x 2 of 8 (fails). 1 of 7 in the first round. So: promising, not proven.
Sensitivity: peak age 3y 6.7/-14.2; 17.5/-27.2. Hold 190 days 20.7/-10.3; 13.6/-25.3. Buying 1 day later 15.9/-12.2; 20.1/-17.2. Straight
Jul 2019-26 21.6/-20.0, 54 trades; without its 3 best stocks 16.4/-22.8. Correlation with Momentum 500 0.54; 20% blend 23.9/-16.9 v 24.2/-18.0.
Plan on 13-17% a year and a 20-28% fall. Paper trading only.

EMA-close exits (brk5.py, 30 combinations, after the other tests). 2y peak + volume, Jul 2019-26 straight: 1 year only 21.6/-20.0; EMA20 daily -0.0/-13.1;
EMA50 weekly 9.0/-16.8; EMA100 weekly 16.2/-16.8; EMA200 weekly 15.4/-18.2; EMA100 weekly or 1 year 16.3/-13.6. User's 6-month range: 1 year 12.7/-31.1;
EMA50 weekly 7.3/-18.6; EMA100 weekly 15.5/-19.7; EMA200 weekly or 1 year 16.2/-19.0. Short EMAs fail; 1 year stays best for 2y, EMA200 weekly or 1 year for 6m.

### Older resistance above the breakout (user's NALCO example) - plan written before any result
Price data began in 2012, so peaks such as 2008 were invisible. Add monthly highs before 2012 (Yahoo, split-adjusted, scaled to our prices
on 2012-14 overlap). Base as before: score 65+, volume 1.5x, above 200-day, 10 slots, sell after 1 year. Versions: OLD = peak 2y+ in the last
10 years; ATH2/ATH5/ATH8 = above the highest price in all history, that peak at least 2/5/8 years old; ROOM15/ROOM30 = OLD, but skipped while an
older higher peak is within 15%/30% above, and bought when that one breaks; TOUCH = ATH2 with the level tested at least twice (highs
within 5%, 6+ months apart); LONG = ATH2, longest base bought first. Same pass conditions. Stocks without old data count as unknown and are
reported.

Older-resistance results (1 Jan 2027), Jul 2019-21; 2022-26; straight: OLD 22.2/-8.4; 20.1/-13.3; 21.6/-20.0. ATH2 22.5/-9.8; 18.9/-15.8; 20.3/-17.3.
ATH5 4.1/-8.7; 13.5/-23.2; 9.9/-23.2. ATH8 4.2/-6.7; 5.3/-26.0; 4.8/-26.0 (only 39 events, mostly cash). ROOM15 25.1/-8.5; 18.8/-14.5; 20.3/-18.6.
ROOM30 25.1/-8.5; 19.0/-17.4; 20.1/-18.6. TOUCH 9.2/-9.2; 6.3/-23.6. LONG 22.5/-9.9; 17.1/-17.9. ATH2 and ROOM miss the +3 point mark in neither period
but do not beat OLD. By event, 1 year later: no older peak 90 cases avg +24, median +11; older peak above 13 cases avg +45, median +10. So no proof the
rule adds return; sample of 13. NALCO: 2008 top 139, closed 127 on 6 Apr 2022, fell to 66; broke the top 29 Jan 2024 at 144, +29% in a year, 292 on 24 Dec 2026.
181 of 679 stocks have no pre-2012 data, mostly later listings.

Correction: Yahoo's old monthly data misses some splits (Radico 2005 high shown as 800, really about 160). Older-resistance test is redone from
daily data with splits and bad prints fixed (deepfix.py); the earlier older-resistance numbers are replaced.

### False-breakout rules - plan written before any result
On the all-time-high rule (ATH2, corrected) and the 2-year rule (OLD), both otherwise sold after 1 year. L = breakout level.
Sell rules: close below L by 0/3/5/8%, at any time; the same 0/3/5/8% only in the first 20 or 60 trading days; weekly close below L by 3%, first 60 days.
Entry confirmation: buy only after 3, 5 or 10 straight closes above L. Re-entry: after a 3% / 60-day false-breakout sale, buy again if it closes above L within 120 days.
Combination: 5-day confirmation + 5% / 60 days. A rule is adopted only if the full-period return is no more than 1 point lower AND the fall is at least
2 points smaller, in both event sets, and neither sub-period fall is more than 1 point deeper.

CORRECTED older-resistance results (split-fixed daily data; ignore the older-resistance numbers above): ATH2 27.6/-7.9; 17.1/-17.1; straight 21.0/-18.6.
OLD 22.2/-8.4; 20.1/-13.3; 21.6/-20.0. ATH5 11.3/-22.0, ATH8 6.2/-27.2, ROOM15 21.0/-19.5, TOUCH 7.5/-22.1, LONG 19.9/-20.5 (straight). By event: no older peak 91 avg +26
median +11; older peak above 12 avg +38 median +7. Radico was wrongly blocked by an unadjusted 2006 split; CIE India truly had a Jan 2008 high of 384.

False-breakout rules (false_breakout.py), straight Jul 2019-26, ATH2 | OLD: hold 21.0/-18.6 | 21.6/-20.0. Sell on any close below the level 4.9/-19.2 | 1.8/-18.6.
3% first 60 days 15.7/-19.8 | 12.9/-20.2. 5% first 20 days 20.8/-23.2 | 20.3/-13.8. **8% first 20 days 20.7/-18.5 | 20.4/-12.3** (median of 11: 20.6/-16.7 | 18.8/-14.8).
Wait 3 closes 21.3/-18.4 | 20.7/-17.4; 5 closes 18.1/-14.7 | 15.7/-18.4. Buy again 17.6/-19.6 | 12.8/-17.9. NO rule met the adoption condition; 8%/20 days just missed.
55 of 100 breakouts closed 3%+ below the level within 60 days; 53% of those were still up after a year (avg +14, v +47 for the rest).

### Later signal candle (user's idea) - plan written before any result
All-time-high rule (corrected data), score 65+, sell after 1 year, 8% below the old peak in the first 20 days = false breakout. The stock first
closes above an all-time high at least 2 years old on ANY volume and goes on watch for W = 20, 60 or 120 trading days. Signal candle = first day in that time
that closes above the old peak and above the previous close, over its 200-day average, with volume 1.5x or 2x the 50-day average; HIGH versions
also need the highest close since the crossing. Bought next open if no more than 15% or 30% above the old peak. 24 versions against the
present rule (1.5x on the crossing day). Adopted only if the full-period return is at least 1 point higher, the fall no more than 1 point deeper, neither
sub-period return more than 1 point lower, and at least half of the versions one step away also beat the present rule's return.

Later-signal-candle results (signal_candle.py; 8%/20-day false-breakout rule on; straight Jul 2019-26, then median of 11): crossing day 1.5x 20.7/-18.5, 20.6/-16.7;
crossing day 2x 15.7/-15.0, 15.2/-15.0; any volume 19.4/-19.4. First later candle within 20 / 60 / 120 days at 1.5x: 20.3/-15.1, 21.0/-15.1, 20.9/-16.3 (median 20.0, 20.0, 19.9);
at 2x: 19.8/-15.7, 18.8/-16.4, 18.2/-18.1. Needing a new high since the crossing changes nothing; buying up to 30% above is 1 point worse. None adopted
(no version 1 point better), but it repairs the 2x rule and catches CIEINDIA (crossed 30 Jan 2023 at 1.3x, signal 1 Feb at 2.6x, +22% in a year).

Audit of the final breakout rules (all-time high 2y+, signal candle within 60 days at 1.5x, score 65+, 8%/20-day rule, 1 year), 1 Jan 2027: 21.0/-15.1, 61 trades.
Look-ahead: all data after 4 cut dates replaced by noise; 48/140/168/264 signal days and 7/21/32/44 trades before the cuts identical, equity difference 0. PASS.
60 of 61 entry prices agree with NSE daily files (one day has no file); all 61 pass an independent rule check; no buy on a locked day. Filings used 8+ days after period end.
153 stopped-trading stocks are in the data. Cost 0.5% a side 20.5/-15.3; bought a day later 19.6/-17.9; ten start quarters 14.6-27.5, all above NIFTY 500 except by only
3.4-3.7 points from Apr and Jul 2021. Hold 230-270 days 18.9-21.7, fall to -20.8. Without PFC, TATAELXSI, RECLTD 16.3/-14.7. 5 trades with doubtful old history
removed: 21.4/-15.8. Known limits: scores cover 235 of 500 members in Jul 2019 (382 by 2021); no dividends or tax; rules chosen on the same years after 150+ versions.

## Breakout portfolio on the dashboard (1 Jan 2027)

- `breakout_paper.py` is the engine, worked through day by day inside Momentum 500's evening update. Checked against the research
  backtest: the same 331 signals and 61 trades (21.0% a year, worst fall -15.2%). Scrambling all data after four dates changes
  nothing before them.
- Starting file `cache/breakout/state.pkl` holds every stock's old high. 85 of 85 randomly chosen stocks matched a fresh read from
  Zerodha and Yahoo within 1%. Stocks that join the NIFTY 500 later are read automatically.
- Starts with no money and switched off. A practice run with Rs 1,00,000 follows the rules meanwhile.
- One Zerodha account: Breakout's shares are in `strategy_holdings`, its cash is what it was given less its own orders; the rest is
  Momentum 500's. New money goes to Momentum 500 unless a share for Breakout is set. Cash can be moved at the evening update.
- SIP test (first lump 10 times the monthly amount, 17 start quarters 2019-23, median yearly return): keep as cash for the next
  buys 15.8; bigger new buys 17.7-17.8; top up held stocks 17.0-17.3; NIFTY 500 10.0. About 40% stays idle. The differences are
  too small to add a rule, so the tested rule stays: new money waits as cash and each new stock gets 10% of the total.
- The old F&O strategy is hidden (`old_strategy_shown`, bottom of Admin); its scan and gap check then do nothing.

### Where to park idle cash (1 Jan 2027)
Momentum 500 holds 36% cash on average (fully in cash 29% of days, 24 spells, median 24 trading days). 2018-26, before tax, return / worst fall:
no parking 19.2/-18.0; liquid fund 21.5/-17.5; arbitrage fund 21.5/-17.5; gold 24.1/-31.7; Parag Parikh Flexi Cap 24.0/-32.2;
HDFC Flexi Cap 21.7/-39.0; Nifty 50 22.2/-38.4. Keep the liquid ETF (LIQUIDCASE, 5.0% in 2026). Breakout: 43% idle on average, parking all
of it is worth about 3 points a year at 6%; keeping three buys free only half of that, and only one buy in 7.5 years would have been short.
So `keep_free()` leaves only the money for today's open orders.

## Breakout: range rule and new exits (2 Jan 2027)

Replaces the all-time-high rule and the one-year holding. Rules are in the header of `breakout_paper.py`.
Ten years (Jan 2017 to 24 Dec 2026), median of 11 lists, 0.20% a side, liquid-fund interest on idle cash, before tax: 20.9/-19.1 against 14.5/-21.5
for the earlier rules and 21.1/-16.2 for Momentum 500. By period (to Jun 2019, to Dec 2021, from 2022): 5.4, 47.6, 16.9.
Nearby settings gave 17.2 to 20.6 and 12 of 15 passed. The plan first written down also sold losers at day 60 and narrowly failed (18.7/-18.7, 13.5 from 2022);
this version was picked after that result, out of about 100 tried on the same years. Expect 17 to 18. Practice only.
Selling at +30% (11.8) or half of it (13.4) hurt. Waiting for a 5% pullback 18.5/-16.8. No old-peak rule at all 14.0/-42.2.
The daily engine against the research engine, without interest on cash: 19.2/-22.2 and 19.4/-22.2; all 95 research buys on the same day, 2 extra.
Each stock's list of unpassed peaks is in `state.pkl`. 67 of 70 stocks matched a fresh read from Zerodha. PRIVISCL's symbol belonged to a penny stock
before 2020; `own_history` now leaves out an earlier company's prices.
