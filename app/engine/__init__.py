"""ProfitPal's calculation engine: pure functions on Decimal, no database or HTTP.

See CALCULATIONS.md for every definition, formula decision and the rounding policy.
"""

from app.engine.calculate import calculate
from app.engine.models import EngineInput, Report
from app.engine.version import CALC_VERSION

__all__ = ["CALC_VERSION", "EngineInput", "Report", "calculate"]
