class CNInfoConnector:
    """Reserved compliant announcement boundary; never bypasses login/CAPTCHA."""
    def announcements(self, code: str, keyword: str = "", days: int = 7) -> list[dict]:
        return []

