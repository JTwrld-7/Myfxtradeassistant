"""Account and runtime guards. The bridge rejects every non-demo account."""


def demo_connection_guard(account_info, terminal_info) -> tuple[bool, str]:
    if account_info is None or terminal_info is None:
        return False, "MT5 account or terminal information is unavailable"
    # MetaTrader5 ACCOUNT_TRADE_MODE_DEMO is 0; CONTEST is 1; REAL is 2.
    if getattr(account_info, "trade_mode", None) != 0:
        return False, "Connected MT5 account is not a DEMO account; live/contest execution is blocked"
    if not bool(getattr(terminal_info, "connected", False)):
        return False, "MT5 terminal is not connected"
    return True, "Verified MT5 demo account"


def demo_account_guard(account_info, terminal_info) -> tuple[bool, str]:
    connected, reason = demo_connection_guard(account_info, terminal_info)
    if not connected:
        return False, reason
    if not bool(getattr(terminal_info, "trade_allowed", False)):
        return False, "Automated trading is disabled in the MT5 terminal"
    if not bool(getattr(account_info, "trade_allowed", False)):
        return False, "Trading is not allowed on this MT5 account"
    if not bool(getattr(account_info, "trade_expert", False)):
        return False, "Expert trading is not allowed on this MT5 account"
    return True, "Verified MT5 demo account"
