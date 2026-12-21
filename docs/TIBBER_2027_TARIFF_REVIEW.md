# What changes for our electricity bill in 2027

Reviewed 21 December 2026 against staging at `d0c5a8e`. Historical estimates use the local meter records and Dutch day-ahead prices.

## Buying and selling in plain English

Think of the grid as a shop that sells electricity to us and buys our leftovers. The exchange price is what electricity costs on the market in that quarter-hour. When we buy, Tibber adds its purchase charge, energy tax and applicable VAT. The dashboard's all-in buy price includes these per-kWh charges. The monthly supplier fee and network charges are separate. Changing when the battery runs does not change those fixed charges. [Tibber's price breakdown](https://tibber.com/nl/stroomprijs)

Through 2026, Tibber's published saldering calculation credits the all-in price at the time of export, minus 2.48 cents per kWh, for exports within the yearly allowance. A year-end correction can apply to exports beyond yearly imports. Buying and selling at roughly the same price was a useful rule of thumb for a single quarter. The buy and sell averages across the year can differ because we buy and sell at different times. [Tibber's 2026 explanation](https://support.tibber.com/hc/nl/articles/48146861121809-Hoe-werkt-salderen-bij-Tibber)

Starting **1 January 2027**, every imported kWh is billed at the all-in buy price and every exported kWh is settled separately at that quarter's exchange price. The export credit loses the energy-tax benefit and markups, and Tibber drops the 2.48-cent sale fee. Winter imports can no longer offset summer exports, even if we import far more than we export over the year. [Tibber's cutover notice](https://support.tibber.com/hc/nl/articles/53156925897233-Salderen-vanaf-2027) · [Dutch government explanation](https://www.rijksoverheid.nl/themas/klimaat-milieu-en-natuur/energie-thuis/salderingsregeling)

| Example for 1 kWh | Normal quarter | Negative market quarter |
|---|---:|---:|
| All-in buy price | 26¢ | 10¢ |
| Exchange price | 10¢ | −2¢ |
| Old formula credits for export | 23.52¢ | 7.52¢ |
| Published 2027 export settlement | 10¢ credit | 2¢ charge |

A solar kWh used in the house can avoid a 26¢ purchase in the first example. Sending it out earns 10¢. Storing it for later can make sense if the battery has space and the later saving, after losses and wear, beats the 10¢ we could earn now. Export can still pay well in expensive quarters.

## What our 2026 records say

Same measured energy, same historical buy price, two ways to value export. Euros and kWh below are rounded.

| Period | Matched import kWh | Matched export kWh | Old formula export € | Exchange-only export € | Difference € |
|---|---:|---:|---:|---:|---:|
| June from 17 June | 537 | 490 | 221 | 137 | 83 |
| July | 1,334 | 1,105 | 341 | 181 | 160 |
| August | 1,301 | 961 | 324 | 180 | 144 |
| September | 1,589 | 1,005 | 404 | 242 | 162 |
| October | 1,830 | 669 | 268 | 161 | 108 |
| November | 1,774 | 24 | 17 | 12 | 5 |
| December through available prices | 1,070 | 49 | 49 | 36 | 13 |
| **Total** | **9,436** | **4,305** | **1,625** | **949** | **676** |

We bought about 2.2 times what we sold in this sample. We still had 4.3 MWh of exports that would be valued differently. Almost all the difference occurred from June through October. A practical sense of scale is **about 16 cents less export credit per exported kWh** across this sample. The matched import spend stayed at €2,698 in both columns by design. Actual 2027 imports, wholesale prices, taxes and how the controller adapts will change the result. The €676 measures the change against the old staging formula for these same flows. It does not measure our actual 2026 bill, predict our 2027 bill, or estimate how much a code fix will save.

The replay found **660 quarters** with a negative exchange price and a zero or positive all-in buy price. We exported in 343 of those quarters, totaling **16.47 kWh**. At the Dutch spot prices in this sample, those exports would have cost about **one cent in total**, while the old formula would have credited €1.81. Staging's test still misses the sign of the export price in every one of those quarters. The much larger historical exposure was the value assigned to ordinary exports, with a separate risk of costly exports in a future, more deeply negative quarter.

### How the replay was built

- Read settlement rows from compacted June–November Parquet and December NDJSON. The recorded span starts 17 June at 08:45 and ends 21 December at 10:15 local time. No January–mid-June coverage was used, so this cannot establish the full-year saldering allowance.
- Key by UTC quarter start rounded from the recorded interval start. Of 17,788 dated settlement rows, 200 shared a quarter key. Prefer usable rows, then explicitly measured meter quality, then the closest endpoints. Require finite nonnegative import and export deltas, a recorded buy price and both endpoints within 90 seconds of the quarter boundaries. Exclude incomplete, stale, recovery and flagged records. Older unflagged counter deltas lack the newer freshness metadata.
- Of 17,588 unique logged quarters, 445 failed these checks and 95 lacked a market price in the retrieved series. The remaining 17,048 joined on absolute timestamps, including the October clock change. Missing quarters are omitted. Tightening endpoint tolerance to 30 seconds yields €674.91 less export value, compared with €676.44 at 90 seconds.
- Multiply recorded export kWh by either recorded buy minus €0.0248 or Dutch spot price in €/MWh divided by 1,000. Some older logs used different sell assumptions. The comparison applies the same old formula throughout. Energy-Charts reports that the NL series is published unchanged from Bundesnetzagentur/SMARD under CC BY 4.0. Use the actual Tibber contract and settlement feed to validate live rates before rollout. [Day-ahead data used in the replay](https://api.energy-charts.info/price?bzn=NL&start=2026-06-17&end=2026-12-21)
- The meter deltas cover all site exports together. They cannot reliably distinguish deliberate battery sales from surplus PV, and the replay held dispatch fixed. Quantifying the savings from changing dispatch requires a separate battery replay with equivalent starting and ending stored energy.

## What staging would do at cutover

- [Summer](../lib/ai_powered_ess.py) and [Winter](../lib/ai_powered_ess_winter.py) both derive the sell price from buy × factor − fee, and both set the feed-in flag from the buy price. [The energy broker](../lib/energy_broker.py) applies that flag to Victron and has a winter fallback that also checks buy. Its price and reporting paths must use the same tariff. Candidate scoring has an explicit sell input but can fall back to the old formula. [Candidate scoring](../lib/ess_strategy_candidates.py)
- In the synthetic example from staging at `bb66902`, the planner can credit 7.52¢ even though the published 2027 sell rate is −2¢, and the positive import price leaves the reserve-independent feed-in cap off. Zeroing the old fee alone would raise that incorrect credit to 10¢. The optimizer can prefer selling or saving battery energy for a sale that is less valuable than keeping it for the house. The staging review does not establish production behavior. [Reviewed baseline](https://github.com/JoshuaDodds/cerbomoticzgx/commit/bb66902689d7cdd9ef8729cde92ead4d5d2bf527)
- Tibber's current project integration fetches the all-in `total` field. The API also documents an `energy` component. Verify for this NL contract that it matches the actual exchange-only settlement, including fees, VAT treatment and rounding, against an independent Dutch quarter and Tibber's bill. A field name alone is insufficient to establish the mapping. [Project price ingestion](../lib/tibber_api.py) · [Tibber API schema](https://developer.tibber.com/api/reference.md)

## What to change before using the 2027 tariff

1. **Give each quarter two prices.** Carry verified all-in import and exchange-only export prices with source, resolution and timestamp. Select the tariff by delivery time in Europe/Amsterdam, including a forecast spanning midnight on New Year's Eve. Keep the 2026 formula for historical comparisons. Handle missing quarter prices explicitly. Buy and household self-supply may use a valid import price while speculative sales wait for a verified export rate. Agree on the feed-in behavior during a missing or stale export price before changing live control.
2. **Use the right price for each decision.** Winter Green should still buy enough at cheap all-in prices to cover the household to the next cheap window, with the outage reserve. Stored energy used at home avoids the future all-in purchase. Summer Trader should compare that saving with actual export revenue. Grid-to-battery-to-grid needs sale revenue to cover the original purchase divided by round-trip efficiency, plus wear and the profit margin. For example, 10¢ grid energy at 85% round-trip efficiency costs about 11.8¢ per delivered kWh before wear. On grey days or with thin spreads, conserve energy for the house. Confirm the contract treatment of grid-charged battery exports before enabling that trade.
3. **Use export price for paid-export protection.** Test that an import price of +10¢ and export price of −2¢ activates the existing cap when enabled, and that recovery restores the configured feed-in behavior. Cover both optimizers, the fallback and legacy sell paths, direct PV export, and active SELL. Ensure high import prices still allow battery discharge to the household. Prove behavior at cutover, on missing data, on reconnect and during daylight-saving transitions.
4. **Show what the household actually pays or earns.** In the timeline and Power Flow, label both current rates in cents/kWh and show a negative sell rate as a charge. Distinguish forecast values from measured Tibber counters and protect historical records during migration. Replay actual dispatch and alternative plans with the same battery boundaries before claiming savings.

## Settings a household should see

| Existing setting | Recommended 2027 treatment |
|---|---|
| `ESS_EXPORT_PRICE_FACTOR` and `ESS_EXPORT_FEE` | Hide for the Tibber NL tariff. Keep accepted for legacy/custom tariff migration, with a visible notice if old values are present but unused by the active tariff. |
| `NEGATIVE_PRICE_FEED_IN_LIMIT_ENABLED` | Keep as **Avoid paying to export**. Describe the export-price trigger and show whether it is active and why. |
| `ESS_MIN_SELL_PRICE` | Rename **Minimum battery sale price** and keep under Advanced. Explain that it governs deliberate battery sales. This machine is set to 17¢. Keep it through migration and review it against the real sell rate and cost model. |
| `ESS_BATTERY_CYCLE_COST`, `ESS_ARBITRAGE_MARGIN`, efficiency and sell hysteresis | Keep existing values under Advanced. Show effective break-even in the UI so the normal workflow needs no mental arithmetic. |
| `TIBBER_PRICE_RESOLUTION`, `OPTIMIZER_SLOT_MINUTES` | Default Tibber NL to 15-minute delivery prices. Keep planner internals and hourly fallback details under Advanced or diagnostics. Show a stale or reduced-resolution badge where relevant. |
| `ESS_NET_METERING_ENABLED` and `ESS_NET_METERING_BATT_MIN_SOC` | These name legacy battery trading controls. Explain or rename them as such and keep them out of the default settings view. They cannot enable legal net metering. |
| `SWITCH_TO_GRID_PRICE_THRESHOLD` | Show only when using the legacy controller. Retain the seasonal reserve and physical import/export limits as independent controls. |

The default settings view should have a **Tibber NL** tariff preset with the automatic transition date and read-only price breakdown, a clear **Winter Green / Summer Trader** choice, and the outage reserve. Put tariff internals, battery model settings and device limits behind Advanced. Preserve existing settings during migration so a software upgrade does not silently change operational limits.
