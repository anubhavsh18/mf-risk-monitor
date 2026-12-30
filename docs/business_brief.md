# Business brief

Personal project. The firm below is made up; the data is real public AMFI data.

## Situation

Think of a mid-sized wealth firm: ~40 relationship managers (RMs), a few thousand retail/HNI clients, client money spread over a few hundred equity and hybrid mutual funds (Direct, Growth).

The research team reviews fund performance once a month in Excel, off factsheets that are already weeks old. Two things slip through:

1. **Risk drift.** A large cap fund starts behaving like a mid cap - more volatile, deeper falls. Clients sold a "low risk" fund are now holding something riskier. That's a suitability problem, not just a performance one.
2. **Laggards stay on the list.** A fund that's trailed its category for a year keeps getting recommended because nobody has the comparison in front of them.

## What the head of research wants

A report refreshed every morning that shows which funds are riskier than their category, which are falling behind, and why. RMs should only see the fund houses they cover.

## Questions the report has to answer

| # | Question | Measure |
|---|---|---|
| Q1 | Which funds are riskier than their own category right now? | 1Y volatility and 1Y max drawdown vs category median / 75th percentile |
| Q2 | Which funds have trailed their category? | 1Y return quartile, 3Y CAGR vs category median |
| Q3 | Is the extra risk paid for? | Sharpe and Sortino (risk-free = liquid fund return) |
| Q4 | Did anything unusual happen to a fund recently? | daily move vs category move, robust z-score |
| Q5 | What do I tell a client about a flagged fund? | short note generated from the numbers |

## Scope

In: open-ended Direct-Growth schemes in 12 SEBI categories (large, mid, small, large & mid, multi, flexi, focused, value, contra, ELSS, aggressive hybrid, balanced advantage), daily NAV from launch. One liquid fund as the risk-free proxy.

Out (for now): holdings, AUM, expense ratios - not in the free NAV feed. No client data. Limiting each RM to their own fund houses is planned, not built yet - there's a sample RM-to-AMC mapping table for it.

## Data

- Source: AMFI daily NAVs, via the free mfapi.in REST API (JSON, no key).
- Endpoints: `/mf` (scheme list), `/mf/{code}` (full history + scheme details), `/mf/{code}/latest`.
- AMFI publishes NAVs by late evening, so the job is meant to run the next morning.

## Rules used for flags

- **Riskier than category**: 1Y volatility above the category's 75th percentile AND 1Y max drawdown worse than the category median
- **Lagging**: 1Y return in the bottom quartile AND 3Y CAGR below median (1Y only if the fund is under 3 years old)
- **Risk not rewarded**: volatility above median AND Sharpe below median
- Red = riskier than category plus one of the others. Amber = any one flag. Categories with under 4 funds aren't rated.

## Limits

- NAV data shows what happened to the price, not why. Notes say so and never give buy/sell advice.
- Category median stands in for a benchmark index (index data isn't in the feed).
- The API is a free community service, so every raw response is archived and failed calls are retried.
