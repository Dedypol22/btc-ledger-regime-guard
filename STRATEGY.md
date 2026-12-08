# Strategy: Regime Guard

The bot trades ETH, SOL and RAY against BTC on 15-minute candles under the
`btc-ledger/v1` protocol, scored by final BTC × (1 − worst drawdown). It is
built for the unseen final window, not fitted to the practice window: every
parameter was chosen for flat, robust optima across walk-forward folds and
block-bootstrap market regimes (base, flat, down, up, high-volatility), never
for the best practice score.

## Internal ledger mirror

The bot keeps an exact replica of the harness ledger: BTC balance, position
quantities in 10^-12 units, pending orders and their fills at the next open,
total holdings at the latest closes, and the equity peak. All sizing and
risk decisions read this mirror, so position weights, the drawdown guard and
the half-weight recovery rule act on the same numbers the scorer sees.

## ETH and SOL: efficiency-gated slow trend

- Signal: the 32-step log return divided by 16-step volatility × √32
  (a vol-scaled trend strength), computed from closes only.
- Entry: trend strength above 0.5, and only when two gates pass:
  trend efficiency |r32| / Σ|r1| over 32 steps at least 0.3 (the move is a
  trend, not chop), and the mean trend strength across ETH, SOL and RAY at
  least 0.1 (alts are strong against BTC as a basket). Gates read the
  history before the current candle.
- Sizing: basket weight 33% of holdings plus 25 points per unit of trend
  strength, capped at 70%, halved while equity is below 99.5% of its peak.
- Exit: trend strength below 0 after at least 6 steps held, a 4.5% trailing
  stop from the position's peak price, or the equity guard (below). After an
  exit the asset cools down for 6 steps.

## Pyramid add-on

While a trend position is held, if the trend strength is very strong
(rK > 1.0) and the position has been held for at least 8 steps, the bot
adds 20% once per position. A strong trend tends to continue, so a small
add-on compounds the winning side; capping it at one 20% add-on per
position bounds the extra risk, and the marker resets whenever the
position is opened or closed (including exits via the guard, the trailing
stop, or the slow exit). Validasi siklus-1 (walk-forward fold 3×96 +
block-bootstrap 60 jendela × 5 rezim, seed 7/11/23, block 8/16/32):
skor dev 1.0197 (final 1.0416) vs 1.0160 (final 1.0378) pada entry yang
berdiri, mean3 bootstrap 1.008–1.010 di semua konfigurasi seed/block
(tidak pernah di bawah entry yang berdiri), dengan drawdown penuh 2.10%
vs 2.09%.

## RAY: confirmed dip engine

RAY is the most volatile of the three and its 15-minute momentum is the
weakest, so it is traded mean-reversion style instead: buy 33% (halved while
underwater) when the vol-scaled 8-step return is below −1.7, the last
2 steps already bounce upward, and the 48-step trend is not crashing
(above −1.2 vol units). Ambang yang lebih dalam hanya mengambil dip yang
benar-benar terkonfirmasi, sehingga trade RAY lebih sedikit tapi
berkualitas lebih tinggi. Exit at +2.0% take-profit, −1.2% stop, when the
8-step return mean-reverts above +1.0, or after 40 steps.

## Drawdown guard and trade guarantee

When equity falls more than 1.8% below the guard anchor, every trend
position is sold, entries pause for 6 steps, and sizing stays halved until
equity recovers to 99.5% of its global peak — the score multiplies final BTC
by (1 − worst drawdown), so containing drawdown is worth more than chasing
the last percent of upside. No new entries are opened from step 240 on, so
late trades cannot add drawdown without time to pay. If no trade has filled
by step 210 (a window with no qualifying signal), the bot buys 20% of the
strongest-trend asset with a 1.5% trailing exit, guaranteeing the
one-filled-trade bar.

## v3: deeper RAY dip + earlier late-stop

RAY dip threshold deepened from −1.3 to −1.7 and the late-stop moved from
step 272 to step 240. Validasi siklus-2 (walk-forward fold 3×96 +
block-bootstrap 60 jendela × 5 rezim, seed 7/11/23, block 8/16/32): skor dev
penuh 1023347380130 (1,0233; final 1,0359; drawdown 12076 ppm; 4 trade) vs
v2 yang berdiri 1019733463737 (1,0197; final 1,0416; drawdown 21002 ppm; 12
trade); folds [1,000; 1,000; 1,011] vs [0,998; 0,991; 1,011]; bootstrap
mean3 (base+down+up) 1,011–1,015 di 5 konfigurasi seed/block vs v2
1,008–1,010, tidak pernah di bawah v2 di konfigurasi mana pun; median
rezim down 0,979–0,984 vs 0,971–0,973; drawdown rezim down 0,95–1,38% vs
1,40–1,89%.

## Determinism

Standard library only, no randomness, no clock, no files, no network: two
executions on the same candles produce byte-identical decision logs.
Malformed input lines are answered with hold, keeping lockstep.
