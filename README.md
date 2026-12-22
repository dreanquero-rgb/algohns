---
title: Algohns
emoji: 🅰️
colorFrom: gray
colorTo: green
sdk: streamlit
app_file: app.py
pinned: false
python_version: "3.11"
---

<!-- The YAML block above is Hugging Face Spaces configuration (ignored on
     GitHub): Python 3.11, Streamlit SDK, app.py. See docs/DEPLOY_HUGGINGFACE.md. -->

# Algohns

A Streamlit platform for government bonds, paper trading and quant research.

> **Paper trading only.** Real-money execution is locked platform-wide: the
> Alpaca engine refuses to build a non-paper client, and the Interactive Brokers
> connection can only read prices.

## Sections

| Page | What it does |
|---|---|
| **Bond Yield & Tax** | 169 real government bonds of 18 countries valued on live levels, plus Borsa Italiana, rendimentibtp.it, an LSEG BTP archive and CSV import. Net and gross yield, duration, convexity, coupon calendar, taxes of several countries. Curves (Nelson-Siegel), spreads and slopes. |
| **Portfolio & Rebalance** | Risk questionnaire, stock screening on measured market cap, beta, volatility, dividend yield and P/E of 508 companies, generated Python, orders on the paper account with the live price in the ticket. |
| **Backtest & Optimize** | Max Sharpe, minimum variance, risk parity, Black-Litterman; walk-forward by default; S&P 500 since 1871. |
| **World Simulation** | World events, supply-chain contagion on 54 companies, bankruptcies, and their effect on a portfolio you can edit while it runs. |
| **HFT Engine** | Intraday strategies on 1-minute bars with stop-loss, position limits and volatility targeting. |
| **Trading Simulation** | An RFQ desk: pick a bond, ask the dealers for a price, hit, lift or pass, and follow your P&L trade by trade. |
| **Code Studio** | Read and edit the engines from the browser (private instances only). |

## Where the prices come from

Every price carries the name of its source. The first one that answers wins:

| | Interactive Brokers | Yahoo Finance | Shipped with the app |
|---|---|---|---|
| Government bonds | bid/ask of the single bond | country ETFs, US yields and futures move the last real close | closes of 21 Dec 2026 |
| Stocks and ETFs | bid/ask | quote with bid/ask, or last 15-minute bar | - |
| Histories, news, fundamentals | - | yes | S&P 500 and US 10-year monthly series, fundamentals table |

Yahoo needs no key and works everywhere. Interactive Brokers is optional and
needs **your own IB Gateway or TWS running on the same machine or network, or reachable through an SSH tunnel**: see
[`docs/ORACLE_SETUP.md`](docs/ORACLE_SETUP.md#interactive-brokers-prices-optional).
It cannot work on Streamlit Community Cloud or Hugging Face.

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt        # or requirements-full.txt for everything
cp .env.example .env                   # Alpaca paper keys, login code, IBKR
streamlit run app.py                   # http://localhost:8501
```

With Docker: `docker compose up --build` (dashboard, Redis, Celery worker, beat).

### Trading with the browser closed

```bash
ALGO_WORKER_ENABLED=true python -m algohns.workers.runner
```

It runs every *enabled* saved strategy: HFT ones each minute, Portfolio ones once
a day. Without `ALGO_WORKER_ENABLED=true` it only logs what it would do. It needs
a machine that never sleeps: [`docs/ORACLE_SETUP.md`](docs/ORACLE_SETUP.md).

## Configuration

Environment variables, `.env`, or the host's secrets. The full list with comments
is in [`.env.example`](.env.example). The ones that matter most:

| Variable | Purpose |
|---|---|
| `ALGO_APP_PASSCODE` | Login code. **Set your own**: the default is in this public repository. |
| `ALPACA_API_KEY`, `ALPACA_SECRET_KEY` | Alpaca **paper** keys, HFT account |
| `ALPACA_PM_API_KEY`, `ALPACA_PM_SECRET_KEY` | Second paper account for Portfolio Management |
| `IBKR_HOST`, `IBKR_PORT` | Your IB Gateway or TWS (read-only prices) |
| `ALGO_WORKER_ENABLED` | Lets the background worker place paper orders |

## Keeping the data current

```bash
python -m algohns.modules.fundamentals   # company figures from Yahoo, about a minute
python scripts/build_world.py            # after changing the simulated world
```

The app also refreshes the company figures from its own button, and the worker
does it once a week. The bond list (`algohns/data/sovereign_bonds.csv`) holds the
issues and their last real close; live levels are applied on top of it.

## More

* [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md): how the code is organised and why
* [`docs/DEPLOY.md`](docs/DEPLOY.md): Streamlit Cloud, Render, Docker, the redirect Worker
* [`docs/DEPLOY_HUGGINGFACE.md`](docs/DEPLOY_HUGGINGFACE.md): Hugging Face Spaces
* `legacy/_worker_v11.js`: the old V11 Worker, kept for reference

## Disclaimer

For research and paper trading only. Tax rates are indicative and configurable:
check them against current law and with your own adviser. Not investment advice.
