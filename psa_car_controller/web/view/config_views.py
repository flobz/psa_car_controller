import logging
from datetime import datetime
from typing import Optional
from urllib import parse

from dash import callback_context, html, dcc
from dash.exceptions import PreventUpdate

from psa_car_controller.psa.otp.otp import new_otp_session
from psa_car_controller.psa.setup.headless_oauth import HeadlessOAuthError, get_oauth_code_headless
from psa_car_controller.psacc.application.car_controller import PSACarController
from psa_car_controller.psacc.application.connection_status import connection_status
from psa_car_controller.psa.setup.app_decoder import InitialSetup
from psa_car_controller.common.mylogger import LOG_FILE
from psa_car_controller.web.app import dash_app
from psa_car_controller.web.login_helpers import error_text, remote_start_error_text
import dash_bootstrap_components as dbc
from dash.dependencies import Output, Input, State

logger = logging.getLogger(__name__)

app = PSACarController()
INITIAL_SETUP: InitialSetup = None

STATUS_REFRESH_MS = 10000


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _fmt_time(value: Optional[str]) -> str:
    if not value:
        return "never"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return value
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone()
    return parsed.strftime("%Y-%m-%d %H:%M:%S")


def _has_client() -> bool:
    return getattr(app, "myp", None) is not None


def _step(label, state, detail=None):
    icons = {"ok": "✅", "error": "❌", "warning": "⚠️", "todo": "⏳"}
    children = [html.Span(icons[state] + " "), html.Strong(label)]
    if detail:
        children += [html.Br(), html.Small(detail, style={"white-space": "pre-wrap"})]
    return html.Li(children, className="list-group-item")


def _account_item(account):
    label = "Account login (step 1)"
    state = account["state"]
    if state == "login_required":
        return _step(label, "error", f"Session rejected by the server since {_fmt_time(account['error_at'])}: "
                                     f"redo step 1.\n{account['error']}")
    if state == "error":
        return _step(label, "warning", f"Token refresh failed at {_fmt_time(account['error_at'])} "
                                       f"(last success {_fmt_time(account['last_ok'])}). It recovers by itself "
                                       f"when the PSA servers answer again.\n{account['error']}")
    if state == "ok":
        return _step(label, "ok", f"Token refreshed at {_fmt_time(account['last_ok'])}")
    return _step(label, "todo", "No token refresh yet since start.")


def _remote_item(remote):
    label = "Remote control (step 2)"
    state = remote["state"]
    if state == "disabled":
        return _step(label, "todo", "Disabled (--remote-disable).")
    if state == "otp_required":
        detail = "Do step 2 (SMS + PIN)."
        if remote.get("error"):
            detail += f"\nError at {_fmt_time(remote['error_at'])}: {remote['error']}"
        return _step(label, "error", detail)
    if state == "error":
        return _step(label, "warning", f"Error at {_fmt_time(remote['error_at'])} "
                                       f"(last success {_fmt_time(remote['last_ok'])}), "
                                       f"usually PSA servers down or slow: {remote['error']}")
    if state == "ok":
        return _step(label, "ok", f"Connected, remote token refreshed at {_fmt_time(remote['last_ok'])}")
    return _step(label, "warning", "Configured but not connected to the PSA MQTT server.")


def _vehicle_item(status):
    lines = [f"{car['label'] or car['vin']}: data from the car dated {_fmt_time(car['data_updated_at'])}"
             for car in status["vehicles"]] or ["no vehicle"]
    vehicle_status = status["vehicle_status"]
    failing = vehicle_status.get("error_at") and (not vehicle_status.get("last_ok")
                                                  or vehicle_status["error_at"] > vehicle_status["last_ok"])
    if failing:
        lines.append(f"Last read from the PSA servers failed at {_fmt_time(vehicle_status['error_at'])} "
                     f"(last success {_fmt_time(vehicle_status.get('last_ok'))}): {vehicle_status['error']}")
    return _step("Vehicle data", "warning" if failing else "ok", "\n".join(lines))


def status_items():
    """Current state of the connections, shown on top of the config page."""
    status = connection_status(app)
    summary_state = {"ok": "ok", "psa_unreachable": "warning"}.get(status["state"], "error")
    summary = _step(status["message"], summary_state)
    if not _has_client():
        return [summary]
    return [summary, _account_item(status["account"]), _remote_item(status["remote"]), _vehicle_item(status)]


def status_card():
    return dbc.Card(className="m-3", children=[
        dbc.CardHeader("Connection status"),
        html.Ul(id="config-status", className="list-group list-group-flush", children=status_items()),
        dcc.Interval(id="config-status-interval", interval=STATUS_REFRESH_MS, n_intervals=0),
    ])


# ---------------------------------------------------------------------------
# Layouts
# ---------------------------------------------------------------------------

setup_config_layout = dbc.Row(dbc.Col(md=12, lg=4, className="m-3", children=[
    dbc.Row(html.H2('Step 1: account login')),
    dbc.Row(html.P("Use the email and password of your brand app (MyPeugeot, MyOpel...). "
                   "The login runs in a headless browser and can take up to a minute.")),
    dbc.Row(className="ms-2", children=[
        dbc.Form([
            html.Div(className="mb-3", children=[
                dbc.Label("Car Brand", html_for="psa-app"),
                dcc.Dropdown(
                    id="psa-app",
                    options=[
                        {"label": "Peugeot", "value": "com.psa.mym.mypeugeot"},
                        {"label": "Opel", "value": "com.psa.mym.myopel"},
                        {"label": "Citroën", "value": "com.psa.mym.mycitroen"},
                        {"label": "DS", "value": "com.psa.mym.myds"},
                        {"label": "Vauxhall", "value": "com.psa.mym.myvauxhall"}
                    ],
                )]),
            html.Div(className="mb-3", children=[
                dbc.Label("Email", html_for="psa-email"),
                dbc.Input(type="email", id="psa-email", placeholder="Enter email", autocomplete="username"),
                dbc.FormText("PSA account email", color="secondary")]),
            html.Div(className="mb-3", children=[
                dbc.Label("Password", html_for="psa-password"),
                dbc.Input(type="password", id="psa-password", placeholder="Enter password",
                          autocomplete="current-password"),
                dbc.FormText("PSA account password", color="secondary")]),
            html.Div(className="mb-3", children=[
                dbc.Label("Country code", html_for="psa-countrycode"),
                dbc.Input(type="text", id="psa-countrycode", placeholder="Enter your country code"),
                dbc.FormText("Example: FR for FRANCE or GB for Great Britain...", color="secondary")]),
            dbc.Row(dbc.Button("Log in", color="primary", id="submit-form")),
            dcc.Loading(
                id="loading-2",
                children=[html.Div([html.Div(id="form_result", className="mt-3")])],
                type="circle",
            ),
        ])
    ])]))

config_otp_layout = dbc.Row(dbc.Col(md=12, lg=4, className="m-3", children=[
    dbc.Row(html.H2('Step 2: remote control (SMS + PIN)')),
    dbc.Row(html.P("Needed for remote commands (charge, preconditioning, wake up). Do step 1 first. "
                   "Each new SMS cancels the previous code: always use the code of the last SMS.")),
    dbc.Form(className="ms-2", children=[
        html.Div(className="mb-3", children=[
            dbc.Label("1. Receive a code by SMS", html_for="ask-sms"),
            html.Div(dbc.Button("Send SMS", color="info", id="ask-sms")),
            dcc.Loading(type="circle", children=html.Div(id="sms-demand-result", className="mt-2"))]),
        html.Div(className="mb-3", children=[
            dbc.Label("2. Code received by SMS", html_for="psa-code"),
            dbc.Input(type="text", id="psa-code", placeholder="Enter code", inputMode="numeric",
                      autocomplete="one-time-code")]),
        html.Div(className="mb-3", children=[
            dbc.Label("3. PIN of your brand app", html_for="psa-pin"),
            dbc.Input(type="password", id="psa-pin", placeholder="Enter PIN", inputMode="numeric"),
            dbc.FormText("The PIN you use in MyPeugeot / MyOpel... for remote commands",
                         color="secondary")]),
        html.Div([
            dbc.Button("Submit", color="primary", id="finish-otp"),
            dcc.Loading(type="circle", children=html.Div(id="opt-result", className="mt-2"))]),
        dcc.Location(id="otp-redirect-url", refresh=True),
        dcc.Interval(id="otp-redirect-interval", interval=5000, n_intervals=0, disabled=True),
    ])]))


def log_layout():
    try:
        with open(LOG_FILE, "r", encoding="utf-8") as f:
            log_text = f.read()
    except Exception as e:
        log_text = f"Can't read log file: {e}"
    return html.H3(className="m-2", children=["Log:", dbc.Container(
        fluid=True,
        style={"height": "80vh",
               "overflow": "auto",
               "display": "flex",
               "flex-direction": "column-reverse",
               "white-space": "pre-line"},
        children=log_text,
        className="m-3 bg-light h5"),
        html.Div(id="empty-div")])


def config_layout(activeTabs="log"):
    return html.Div([
        status_card(),
        dbc.Tabs(active_tab=activeTabs, children=[
            dbc.Tab([setup_config_layout], label="1. Account login", tab_id="login"),
            dbc.Tab([config_otp_layout], label="2. Remote control (OTP)", tab_id="otp"),
            dbc.Tab([log_layout()], label="Log", tab_id="log")])])


# ---------------------------------------------------------------------------
# Callbacks
# ---------------------------------------------------------------------------

@dash_app.callback(
    Output("config-status", "children"),
    Input("config-status-interval", "n_intervals"))
def refresh_status(n_intervals):  # pylint: disable=unused-argument
    return status_items()


def _login_report(steps, color, footer=None):
    children = [html.Ul(steps, className="list-group mb-2")]
    if footer is not None:
        children.append(footer)
    return dbc.Alert(children, color=color)


def _headless_debug(e: HeadlessOAuthError):
    return html.Details([
        html.Summary("Debug information (please include in GitHub issue)"),
        dbc.Label("Last URL:"),
        dbc.Input(value=e.url, readonly=True, style={"margin-bottom": "10px"}),
        dbc.Label("Console Logs:"),
        dbc.Textarea(value="\n".join(e.logs), readonly=True,
                     style={"height": "100px", "font-family": "monospace", "font-size": "12px",
                            "margin-bottom": "10px"}),
        dbc.Label("HTML Content:"),
        dbc.Textarea(value=e.html, readonly=True,
                     style={"height": "200px", "font-family": "monospace", "font-size": "12px"}),
    ])


@dash_app.callback(
    Output("form_result", "children"),
    Input("submit-form", "n_clicks"),
    State("psa-app", "value"),
    State("psa-email", "value"),
    State("psa-password", "value"),
    State("psa-countrycode", "value"))
def connectPSA(n_clicks, app_name, email, password, countrycode):  # pylint: disable=unused-argument
    ctx = callback_context
    if not ctx.triggered:
        return ""
    missing = [name for name, value in (("brand", app_name), ("email", email), ("password", password),
                                        ("country code", countrycode)) if not value]
    if missing:
        return dbc.Alert("Missing: " + ", ".join(missing), color="danger")
    logger.info("Initial setup...")
    global INITIAL_SETUP
    steps = []

    # 1. brand app parameters + credentials check
    try:
        INITIAL_SETUP = InitialSetup(app_name, email, password, countrycode.strip().upper())
        auth_url = INITIAL_SETUP.psacc.manager.generate_redirect_url()
        scheme = INITIAL_SETUP.psacc.manager.redirect_uri.split("://")[0]
        steps.append(_step("Credentials accepted by the brand server", "ok"))
    except Exception as e:  # pylint: disable=broad-except
        logger.exception("Initial setup:")
        steps.append(_step("Credentials check", "error", error_text(e)))
        return _login_report(steps, "danger")

    # 2. OAuth login in a headless browser
    manual_link = html.A(
        "Complete the login manually",
        href=f"{dash_app.config.requests_pathname_prefix}config_connect?url={parse.quote(auth_url)}")
    try:
        code = get_oauth_code_headless(auth_url, email, password, scheme)
        steps.append(_step("Login in the headless browser", "ok"))
    except HeadlessOAuthError as e:
        logger.warning("Headless OAuth failed: %s", e)
        steps.append(_step("Login in the headless browser", "error", str(e)))
        return _login_report(steps, "warning", html.Div([manual_link, html.Hr(), _headless_debug(e)]))
    except Exception as e:  # pylint: disable=broad-except
        logger.exception("Headless OAuth failed:")
        steps.append(_step("Login in the headless browser", "error", error_text(e)))
        return _login_report(steps, "warning", manual_link)

    # 3. token exchange, vehicles, restart of the app with the new session
    try:
        INITIAL_SETUP.connect(code)
    except Exception as e:  # pylint: disable=broad-except
        logger.exception("Initial setup connect:")
        steps.append(_step("Session opened and vehicles fetched", "error", error_text(e)))
        return _login_report(steps, "danger", html.P("Fix the problem above, then click Log in again."))
    steps.append(_step("Session opened and vehicles fetched", "ok"))
    return _login_report(steps, "success", html.Div([
        "Login successful. Next, if remote control is not OK in the status above: ",
        html.A("step 2, remote control (SMS + PIN)",
               href=dash_app.config.requests_pathname_prefix + "config_otp"),
        "."]))


@dash_app.callback(
    Output("sms-demand-result", "children"),
    Input("ask-sms", "n_clicks"))
def askCode(n_clicks):  # pylint: disable=unused-argument
    ctx = callback_context
    if ctx.triggered:
        if not _has_client():
            return dbc.Alert("Do step 1 (account login) first.", color="danger")
        if app.myp.manager.login_required:
            return dbc.Alert("The account session is expired: redo step 1 first.", color="danger")
        try:
            app.myp.remote_client.get_sms_otp_code()
            return dbc.Alert(f"SMS requested at {datetime.now().strftime('%H:%M:%S')}. "
                             "Only the code of this last SMS is valid.", color="success")
        except Exception as e:  # pylint: disable=broad-except
            logger.exception("askCode:")
            return dbc.Alert(error_text(e), color="danger")
    raise PreventUpdate()


@dash_app.callback(
    [Output("opt-result", "children"),
     Output("otp-redirect-interval", "disabled")],
    Input("finish-otp", "n_clicks"),
    State("psa-pin", "value"),
    State("psa-code", "value"))
def finishOtp(n_clicks, code_pin, sms_code):  # pylint: disable=unused-argument
    ctx = callback_context
    if ctx.triggered:
        if not sms_code or not code_pin:
            return dbc.Alert("Enter both the SMS code and the PIN.", color="danger"), True
        if not _has_client():
            return dbc.Alert("Do step 1 (account login) first.", color="danger"), True
        try:
            otp_session = new_otp_session(sms_code.strip(), code_pin.strip(), app.myp.remote_client.otp)
            app.myp.remote_client.otp = otp_session
            app.myp.save_config()
            started = app.start_remote_control()
            if started is None:
                return dbc.Alert("The SMS code and the PIN were accepted, but remote control is disabled in the "
                                 "psacc options (--remote-disable).", color="info"), True
            if started is False:
                remote = app.myp.remote_client
                return dbc.Alert(remote_start_error_text(remote.last_remote_error, remote.last_remote_error_kind),
                                 color="warning"), True
            home = dash_app.get_relative_path("/")
            alert = dbc.Alert(
                ["Remote control configured! Redirecting to home in 5 seconds… ",
                 html.A("Go to home now", href=home)], color="success")
            return alert, False  # enable the interval -> auto-redirect
        except Exception as e:  # pylint: disable=broad-except
            logger.exception("finishOtp:")
            return dbc.Alert(error_text(e), color="danger"), True  # keep interval disabled on error
    raise PreventUpdate()


@dash_app.callback(
    Output("otp-redirect-url", "href"),
    Input("otp-redirect-interval", "n_intervals"))
def otp_redirect_home(n_intervals):
    if n_intervals and n_intervals > 0:
        return dash_app.get_relative_path("/")
    raise PreventUpdate()
