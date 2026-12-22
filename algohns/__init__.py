"""Algohns: government bonds, paper trading and quant research platform.

``app.py`` is the Streamlit entry point. In this package:

    modules     the engines (bonds, quotes, screening, backtest, simulations)
    app_pages   one Streamlit page per section
    panels      page sections shared by more than one page
    core        price downloads, saved strategies, small helpers
    workers     background auto-trading (paper accounts)
    data        datasets shipped with the app

Heavy optional packages (QuantLib, PyPortfolioOpt, ib_async, Celery) are imported
lazily: without them the app runs and says what to `pip install`.
"""

__version__ = "12.0.0"
__all__ = ["__version__"]
