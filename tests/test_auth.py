import pytest

from ahd.api.auth import (
    DISCOVERY_URL,
    IMS_TOKEN_URL,
    NO_ACCESS,
    NO_COMPANY,
    NOT_FROM_ADOBE,
    RETRY_AFTER_CAP,
    SCOPE_REJECTED,
    SIGN_IN_TRIES,
    WRONG_CLIENT_ID,
    WRONG_ORG,
    WRONG_SECRET,
    SignInError,
    get_token,
    sign_in,
)
from ahd.config import Credentials, OptionNameError

FULL_SCOPES = "openid, AdobeID, read_organizations, additional_info.projectedProductContext"
CREDS = Credentials("ORG1@AdobeOrg", "client-abc", "secret-xyz", FULL_SCOPES)


class Resp:
    def __init__(self, status, body, headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class Session:
    def __init__(self, token, discovery=(200, None)):
        self.token = token
        self.discovery = discovery
        self.calls = []

    def post(self, url, data=None, timeout=None):
        self.calls.append(("POST", url, data))
        return Resp(*self.token)

    def get(self, url, headers=None, timeout=None):
        self.calls.append(("GET", url, headers))
        return Resp(*self.discovery)


GOOD_TOKEN = (200, {"access_token": "TOKEN-1", "expires_in": 86399})


def orgs(*entries):
    return (200, {"imsOrgs": list(entries)})


def org(org_id="ORG1@AdobeOrg", companies=("co1",)):
    return {
        "imsOrgId": org_id,
        "companies": [{"globalCompanyId": c, "companyName": f"Name {c}"} for c in companies],
    }


def _fails(session, creds=CREDS, company_id=None):
    with pytest.raises(SignInError) as e:
        sign_in(session, creds, company_id)
    text = str(e.value)
    assert creds.secret not in text and "TOKEN-1" not in text
    return text


def test_sign_in_builds_header():
    s = Session(GOOD_TOKEN, orgs(org(companies=("co1", "co2"))))
    result = sign_in(s, CREDS)
    assert result.company_id == "co1"
    assert (result.company_name, result.companies) == ("Name co1", 2)
    assert result.header["Authorization"] == "Bearer TOKEN-1"
    assert result.header["x-api-key"] == "client-abc"
    assert result.header["x-proxy-global-company-id"] == "co1"
    assert s.calls[0][:2] == ("POST", IMS_TOKEN_URL)
    assert s.calls[0][2]["client_secret"] == "secret-xyz"
    assert s.calls[1][:2] == ("GET", DISCOVERY_URL)
    assert s.calls[1][2]["x-gw-ims-org-id"] == "ORG1@AdobeOrg"


def test_org_match_ignores_case_and_picks_the_right_org():
    s = Session(GOOD_TOKEN, orgs(org("OTHER@AdobeOrg", ("x",)), org("org1@adobeorg", ("co9",))))
    assert sign_in(s, CREDS).company_id == "co9"


def _wrong_company(session, company_id):
    """The error for a login company that the credential cannot see. It is an error of the
    option, not of the sign-in."""
    with pytest.raises(OptionNameError) as e:
        sign_in(session, CREDS, company_id)
    text = str(e.value)
    assert CREDS.secret not in text and "TOKEN-1" not in text
    return text


def test_chosen_company():
    s = Session(GOOD_TOKEN, orgs(org(companies=("co1", "co2"))))
    assert sign_in(s, CREDS, "co2").company_id == "co2"
    assert sign_in(s, CREDS, "name CO2").company_id == "co2"  # by name, any case
    text = _wrong_company(s, "co3")
    assert "cannot see the login company 'co3'" in text
    assert "Name co1 (co1), Name co2 (co2)" in text


def test_a_company_name_that_more_than_one_company_has_is_an_option_error():
    twins = [{"globalCompanyId": c, "companyName": "Twin"} for c in ("co1", "co2")]
    other = {"globalCompanyId": "co3", "companyName": "Other"}
    s = Session(GOOD_TOKEN, orgs({"imsOrgId": "ORG1@AdobeOrg", "companies": [*twins, other]}))
    with pytest.raises(OptionNameError) as e:
        sign_in(s, CREDS, "twin")
    assert str(e.value) == (
        "--company 'twin' matches 2 login companies: Twin (co1), Twin (co2). Give the global "
        "company ID to choose one."
    )
    assert sign_in(s, CREDS, "co2").company_id == "co2"
    assert sign_in(s, CREDS).company_id == "co1"


def test_a_global_company_id_wins_over_a_name_that_is_the_same_text():
    named = {"globalCompanyId": "co1", "companyName": "co2"}
    other = {"globalCompanyId": "co2", "companyName": "Other"}
    s = Session(GOOD_TOKEN, orgs({"imsOrgId": "ORG1@AdobeOrg", "companies": [named, other]}))
    assert sign_in(s, CREDS, "co2").company_id == "co2"
    assert sign_in(s, CREDS, "CO2").company_id == "co2"


def test_the_company_list_of_the_error_cannot_change_the_terminal():
    evil = {"globalCompanyId": "co\x1b[2J1", "companyName": "Evil\x1b[2J\u202eco"}
    s = Session(GOOD_TOKEN, orgs({"imsOrgId": "ORG1@AdobeOrg", "companies": [evil]}))
    text = _wrong_company(s, "co3")
    assert "It can see: Evil?[2J?co (co?[2J1)." in text


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        (
            (400, {"error": "invalid_client", "error_description": "invalid client_id parameter"}),
            WRONG_CLIENT_ID,
        ),
        (
            (
                400,
                {"error": "invalid_client", "error_description": "invalid client_secret parameter"},
            ),
            WRONG_SECRET,
        ),
        ((400, {"error": "invalid_scope", "error_description": "bad"}), SCOPE_REJECTED),
    ],
)
def test_token_errors(token, expected):
    assert _fails(Session(token)) == expected


def test_token_other_error_names_status_and_code():
    text = _fails(Session((418, {"error": "teapot"})))
    assert "HTTP 418" in text and "teapot" in text


class ScriptedSession(Session):
    """Answers the token requests in turn. An exception in the script is raised."""

    def __init__(self, *answers):
        super().__init__(GOOD_TOKEN, orgs(org()))
        self.answers = list(answers)

    def post(self, url, data=None, timeout=None):
        self.calls.append(("POST", url, data))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return Resp(*answer)


@pytest.fixture
def waits(monkeypatch):
    from ahd.api import auth

    seen = []
    monkeypatch.setattr(auth, "_sleep", seen.append)
    return seen


def _posts(session):
    return [c for c in session.calls if c[0] == "POST"]


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_a_temporary_sign_in_error_is_tried_again(waits, status):
    s = ScriptedSession((status, None), (status, {"error": "server_error"}), GOOD_TOKEN)
    assert sign_in(s, CREDS).header["Authorization"] == "Bearer TOKEN-1"
    assert len(_posts(s)) == 3 and len(waits) == 2


def test_a_network_error_in_sign_in_is_tried_again(waits):
    import requests

    s = ScriptedSession(requests.ConnectionError("https://ims/x"), GOOD_TOKEN)
    assert sign_in(s, CREDS).company_id == "co1"
    assert len(_posts(s)) == 2 and len(waits) == 1


def test_a_lasting_network_error_in_sign_in_is_raised(waits):
    import requests

    s = ScriptedSession(*[requests.Timeout("t")] * SIGN_IN_TRIES)
    with pytest.raises(requests.Timeout):
        sign_in(s, CREDS)
    assert len(_posts(s)) == SIGN_IN_TRIES


@pytest.mark.parametrize("status", [429, 500, 503])
def test_a_lasting_server_error_says_it_is_temporary(waits, status):
    """HTTP 429 or a 5xx after every try is sign_in_failed, with a message that names the
    status and says that the cause can be at Adobe."""
    from ahd.api.auth import SignInUnavailable

    s = ScriptedSession(*[(status, {"error": "server_error"})] * SIGN_IN_TRIES)
    with pytest.raises(SignInUnavailable) as e:
        sign_in(s, CREDS)
    text = str(e.value)
    assert (e.value.code, e.value.step) == ("sign_in_failed", "sign_in")
    assert f"HTTP {status}, error server_error {SIGN_IN_TRIES} times" in text
    assert "The cause can be at Adobe" in text and "try again." in text
    assert "Check the credential" not in text and "secret-xyz" not in text
    assert len(_posts(s)) == SIGN_IN_TRIES and len(waits) == SIGN_IN_TRIES - 1


def test_a_wrong_credential_is_not_tried_again(waits):
    bad = (400, {"error": "invalid_client", "error_description": "invalid client_secret"})
    s = ScriptedSession(bad)
    assert _fails(s) == WRONG_SECRET
    assert len(_posts(s)) == 1 and waits == []


def test_the_error_of_the_sign_in_answer_cannot_change_the_terminal():
    # The answer may come from a proxy, so its error field is not trusted.
    text = _fails(Session((401, {"error": "bad\x1b[2J\u061cx"})))
    assert "HTTP 401, error bad?[2J?x." in text and "\x1b" not in text


def test_token_not_json():
    text = _fails(Session((404, None)))
    assert "HTTP 404" in text and "error" not in text.split("HTTP 404")[1].split(".")[0]


@pytest.mark.parametrize("body", [None, {"nope": 1}, ["TOKEN-1"], {"access_token": ""}])
def test_token_200_without_token_says_it_is_not_from_adobe(body):
    text = _fails(Session((200, body)))
    assert text == NOT_FROM_ADOBE
    assert "did not come from Adobe's sign-in service" in text and "proxy" in text
    assert "Check the credential" not in text


def test_a_sign_in_page_of_the_network_is_not_from_adobe():
    """A proxy or a network sign-in page answers HTTP 200 with an HTML page."""

    class Html(Resp):
        def json(self):
            raise ValueError("Expecting value: line 1 column 1 (char 0)")

    class HtmlSession(Session):
        def post(self, url, data=None, timeout=None):
            return Html(200, "<html><body>Please log in to the Wi-Fi</body></html>")

    assert _fails(HtmlSession(GOOD_TOKEN)) == NOT_FROM_ADOBE


def test_a_dropped_connection_in_sign_in_is_tried_again(waits):
    import requests

    s = ScriptedSession(requests.exceptions.ChunkedEncodingError("dropped"), GOOD_TOKEN)
    assert sign_in(s, CREDS).header["Authorization"] == "Bearer TOKEN-1"
    assert len(_posts(s)) == 2 and len(waits) == 1


class HeaderSession(Session):
    """Answers the token requests in turn, each as (status, body, headers)."""

    def __init__(self, *answers):
        super().__init__(GOOD_TOKEN, orgs(org()))
        self.answers = list(answers)

    def post(self, url, data=None, timeout=None):
        self.calls.append(("POST", url, data))
        return Resp(*self.answers.pop(0))


def test_a_rate_limit_waits_for_its_retry_after(waits):
    s = HeaderSession(
        (429, None, {"Retry-After": "7"}), (429, None, {"Retry-After": "11"}), GOOD_TOKEN
    )
    assert sign_in(s, CREDS).company_id == "co1"
    assert waits == [7.0, 11.0]


def test_a_short_retry_after_keeps_the_own_wait(waits):
    s = HeaderSession((429, None, {"Retry-After": "0"}), (429, None, {}), GOOD_TOKEN)
    assert sign_in(s, CREDS).company_id == "co1"
    assert waits == [1.0, 3.0]


def test_a_long_retry_after_in_sign_in_is_capped(waits):
    s = HeaderSession((429, None, {"Retry-After": "3600"}), GOOD_TOKEN)
    assert sign_in(s, CREDS).company_id == "co1"
    assert waits == [RETRY_AFTER_CAP]


def test_a_retry_after_date_keeps_the_own_wait(waits):
    date = "Wed, 18 Nov 2026 07:28:00 GMT"
    s = HeaderSession((429, None, {"Retry-After": date}), GOOD_TOKEN)
    assert sign_in(s, CREDS).company_id == "co1"
    assert waits == [1.0]


def test_the_wait_of_the_caller_gets_the_retry_after(waits):
    s = HeaderSession((429, None, {"Retry-After": "5"}), GOOD_TOKEN)
    seen = []
    token = get_token(s, CREDS, wait=lambda seconds: seen.append(seconds))
    assert token == "TOKEN-1"
    assert seen == [5.0] and waits == []


def test_wrong_org_id():
    assert _fails(Session(GOOD_TOKEN, orgs(org("OTHER@AdobeOrg")))) == WRONG_ORG


def test_no_orgs_with_missing_scopes_names_them():
    creds = Credentials("ORG1@AdobeOrg", "client-abc", "secret-xyz", "openid AdobeID")
    text = _fails(Session(GOOD_TOKEN, orgs()), creds)
    assert "scopes are wrong" in text and "additional_info.projectedProductContext" in text
    assert "openid," not in text


def test_no_orgs_with_full_scopes_is_product_profile():
    assert _fails(Session(GOOD_TOKEN, orgs())) == NO_COMPANY


def test_org_without_companies_is_product_profile():
    assert _fails(Session(GOOD_TOKEN, orgs(org(companies=())))) == NO_COMPANY


def _error(session):
    with pytest.raises(SignInError) as e:
        sign_in(session, CREDS)
    assert CREDS.secret not in str(e.value) and "TOKEN-1" not in str(e.value)
    return e.value


@pytest.mark.parametrize("status", [400, 404, 409])
def test_another_4xx_of_discovery_is_a_failed_product_check_that_names_the_status(status):
    error = _error(Session(GOOD_TOKEN, (status, {"error": "x"})))
    assert (error.code, error.step) == ("product_check_failed", "product_access")
    assert f"discovery call answered HTTP {status}." in str(error)


@pytest.mark.parametrize("body", [None, [1], "text"], ids=["not JSON", "a list", "a string"])
def test_a_discovery_answer_that_cannot_be_read_is_a_failed_product_check(body):
    error = _error(Session(GOOD_TOKEN, (200, body)))
    assert (error.code, error.step) == ("product_check_failed", "product_access")
    assert "could not read the answer of the Analytics discovery call" in str(error)


@pytest.mark.parametrize("status", [401, 403])
def test_401_and_403_of_discovery_mean_no_access_to_analytics(status):
    error = _error(Session(GOOD_TOKEN, (status, {"error": "x"})))
    assert (error.code, error.step) == ("no_product_access", "product_access")
    assert str(error) == NO_ACCESS.format(status=status)
    assert "Adobe Analytics product profile" in str(error)


class ScriptedDiscovery(Session):
    """Answers the discovery calls in turn. An exception in the script is raised."""

    def __init__(self, *answers):
        super().__init__(GOOD_TOKEN)
        self.answers = list(answers)

    def get(self, url, headers=None, timeout=None):
        self.calls.append(("GET", url, headers))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return Resp(*answer)


def _gets(session):
    return [c for c in session.calls if c[0] == "GET"]


@pytest.mark.parametrize("status", [429, 500, 503])
def test_a_temporary_discovery_error_is_tried_again(waits, status):
    s = ScriptedDiscovery((status, None), (status, {"error": "x"}), orgs(org()))
    assert sign_in(s, CREDS).company_id == "co1"
    assert len(_gets(s)) == 3 and waits == [1.0, 3.0]


def test_a_network_error_in_discovery_is_tried_again(waits):
    import requests

    s = ScriptedDiscovery(requests.ConnectionError("https://analytics/x"), orgs(org()))
    assert sign_in(s, CREDS).company_id == "co1"
    assert len(_gets(s)) == 2 and len(waits) == 1


def test_a_lasting_network_error_in_discovery_is_raised(waits):
    import requests

    s = ScriptedDiscovery(*[requests.Timeout("t")] * SIGN_IN_TRIES)
    with pytest.raises(requests.Timeout):
        sign_in(s, CREDS)
    assert len(_gets(s)) == SIGN_IN_TRIES


def test_a_lasting_discovery_server_error_says_it_is_temporary(waits):
    from ahd.api.auth import SignInUnavailable

    s = ScriptedDiscovery(*[(503, None)] * SIGN_IN_TRIES)
    with pytest.raises(SignInUnavailable) as e:
        sign_in(s, CREDS)
    text = str(e.value)
    assert "discovery call answered HTTP 503 3 times" in text
    assert "This is a problem at Adobe, not with the credential" in text
    assert (e.value.code, e.value.step) == ("product_check_failed", "product_access")
    assert "secret-xyz" not in text and "TOKEN-1" not in text and "https" not in text
    assert len(_gets(s)) == SIGN_IN_TRIES and len(waits) == SIGN_IN_TRIES - 1


@pytest.mark.parametrize("status", [403, 404])
def test_a_discovery_error_that_is_not_temporary_is_not_tried_again(waits, status):
    s = ScriptedDiscovery((status, {"error": "x"}))
    assert f"discovery call answered HTTP {status}" in _fails(s)
    assert len(_gets(s)) == 1 and waits == []


def test_a_lasting_rate_limit_of_discovery_is_a_failed_product_check(waits):
    s = ScriptedDiscovery(*[(429, None)] * SIGN_IN_TRIES)
    error = _error(s)
    assert (error.code, error.step) == ("product_check_failed", "product_access")
    assert "discovery call answered HTTP 429 3 times" in str(error)


def test_a_wait_that_is_cut_short_ends_the_tries(waits):
    """The client passes the wait of its stop signal, so Ctrl-C ends the tries at once."""
    from ahd.api.auth import SignInUnavailable, get_token

    cut = []
    s = ScriptedSession(*[(503, None)] * SIGN_IN_TRIES)
    with pytest.raises(SignInUnavailable):
        get_token(s, CREDS, wait=lambda seconds: cut.append(seconds) or True)
    assert len(_posts(s)) == 1 and cut == [1.0] and waits == []


def test_a_wait_that_is_cut_short_after_a_network_error_raises_it(waits):
    import requests

    from ahd.api.auth import get_token

    s = ScriptedSession(requests.ConnectionError("c"), GOOD_TOKEN)
    with pytest.raises(requests.ConnectionError):
        get_token(s, CREDS, wait=lambda seconds: True)
    assert len(_posts(s)) == 1


def test_a_wait_that_runs_its_full_time_goes_on(waits):
    from ahd.api.auth import get_token

    s = ScriptedSession((503, None), GOOD_TOKEN)
    assert get_token(s, CREDS, wait=lambda seconds: False) == "TOKEN-1"
    assert len(_posts(s)) == 2


@pytest.mark.parametrize("companies", [5, "text", {"globalCompanyId": "co1"}])
def test_companies_in_another_form_are_no_company(companies):
    entry = {"imsOrgId": "ORG1@AdobeOrg", "companies": companies}
    assert _fails(Session(GOOD_TOKEN, orgs(entry))) == NO_COMPANY


@pytest.mark.parametrize("found", [5, "text", {"imsOrgId": "ORG1@AdobeOrg"}])
def test_orgs_in_another_form_are_no_org(found):
    assert _fails(Session(GOOD_TOKEN, (200, {"imsOrgs": found}))) == NO_COMPANY


def test_the_text_from_adobe_holds_no_secret_and_only_the_masked_client_id():
    creds = Credentials("ORG1@AdobeOrg", "client-abc-0123456789", "secret-xyz", FULL_SCOPES)
    said = f"The client {creds.client_id} sent {creds.secret}. " + "x" * 300
    body = {"error": "access_denied", "error_description": said}
    with pytest.raises(SignInError) as e:
        get_token(Session((400, body)), creds)
    text = e.value.adobe_text
    assert text.startswith("The client clie****6789 sent ****. xxx") and len(text) == 200
    assert creds.secret not in text and creds.client_id not in text


@pytest.mark.parametrize("status", [400, 503])
def test_the_error_of_the_sign_in_answer_holds_no_secret_and_only_the_masked_client_id(
    status, waits
):
    # A proxy may send the request back in the error field of its answer.
    creds = Credentials("ORG1@AdobeOrg", "client-abc-0123456789", "secret-xyz", FULL_SCOPES)
    body = {"error": f"rejected {creds.secret} {creds.client_id} " + "x" * 300}
    with pytest.raises(SignInError) as e:
        get_token(Session((status, body)), creds)
    text = str(e.value)
    assert f"HTTP {status}, error rejected **** clie****6789 xxx" in text
    assert creds.secret not in text and creds.client_id not in text
    assert len(text) < 500


def test_a_lasting_server_error_of_the_sign_in_is_sign_in_failed_with_its_own_message(waits):
    body = {"error": "server_error", "error_description": "Service temporarily unavailable"}
    with pytest.raises(SignInError) as e:
        get_token(Session((503, body)), CREDS)
    assert e.value.code == "sign_in_failed" and e.value.step == "sign_in"
    assert e.value.adobe_text == ""
    assert str(e.value) == (
        "Sign-in failed: Adobe's sign-in service answered HTTP 503, error server_error 3 times. "
        "Adobe's message: Service temporarily unavailable. The cause can be at Adobe, so the "
        "credential may be right. Wait a few minutes and try again."
    )


def test_the_message_of_a_lasting_server_error_is_cut_after_the_secret_is_removed(waits):
    creds = Credentials("ORG1@AdobeOrg", "client-abc-0123456789", "secret-xyz", FULL_SCOPES)
    said = "x" * 195 + creds.secret + "y" * 300
    with pytest.raises(SignInError) as e:
        get_token(Session((503, {"error_description": said})), creds)
    text = str(e.value)
    assert f"Adobe's message: {'x' * 195}****y. The cause can be at Adobe" in text
    assert creds.secret not in text and "secr" not in text and "y" * 10 not in text
