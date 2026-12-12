"""Give the demo analyst read access to Finance through MCP and Superset UI."""

import os

from superset.app import create_app
from werkzeug.security import check_password_hash


def configure():
    from superset import db, security_manager
    from superset.models.core import Database

    finance = db.session.query(Database).filter_by(database_name="Finance").one()
    role = security_manager.add_role("FinanceLabReader")
    permissions = {
        ("can_read", "Dashboard"), ("can_read", "Chart"),
        ("can_read", "Dataset"), ("can_read", "Database"),
        ("can_execute_sql_query", "SQLLab"), ("database_access", finance.perm),
    }
    # Dashboard navigation, discovery and chart rendering use additional UI endpoints.
    ui = {
        ("can_dashboard", "Superset"), ("can_dashboard_permalink", "Superset"),
        ("can_welcome", "Superset"), ("can_explore_json", "Superset"),
        ("can_slice", "Superset"), ("can_list", "DashboardModelView"),
        ("can_read", "DashboardFilterStateRestApi"), ("can_read", "DashboardPermalinkRestApi"),
        ("can_read", "DashboardFilterState"), ("can_read", "DashboardPermalink"),
        ("can_read", "Tag"), ("can_read", "CssTemplate"),
        ("can_read", "SecurityRestApi"),
        ("can_my_roles", "Api"), ("menu_access", "Dashboards"),
        ("menu_access", "Charts"), ("menu_access", "Datasets"),
    }
    granted = []
    for action, view in sorted(permissions | ui):
        entry = security_manager.find_permission_view_menu(action, view)
        if entry is None:
            if (action, view) in permissions:
                raise RuntimeError(f"Superset permission missing: {action} on {view}")
            continue
        granted.append(entry)
    role.permissions = granted
    password = os.environ["ANALYST_PASSWORD"]
    user = security_manager.find_user(username="analyst")
    if user is None:
        user = security_manager.add_user("analyst", "BI", "Analyst", "analyst@example.invalid", role, password)
        if not user:
            raise RuntimeError("Could not create the demo analyst")
    else:
        user.roles = [role]
        user.active = True
        if not check_password_hash(user.password, password):
            security_manager.reset_password(user.id, password)
    db.session.commit()
    print(f"Analyst ready: {len(granted)} role permissions on Finance")


if __name__ == "__main__":
    with create_app().app_context():
        configure()
