"""Command-line tasks: ``flask --app app <command>``."""

from datetime import datetime

import click

from biblion.extensions import db


def register(app):
    @app.cli.command("load-prospectus")
    def load_prospectus():
        """Publish the prospectus in bundled_prospectus if it has never been loaded."""
        from biblion.curriculum.prospectus import load_bundled_prospectus

        version = load_bundled_prospectus()
        db.session.commit()
        if version is None:
            print("Nothing to load: no file in bundled_prospectus, or it was loaded before.")
        else:
            print(f"{version.status_label}: {version.label} ({len(version.entries)} modules).")

    @app.cli.command("send-study-reminders")
    def send_study_reminders():
        """Send one privacy-safe goal reminder at the selected cadence."""
        from biblion.models import Notification, StudentPreference, User, utcnow_naive
        from biblion.messaging.notifications import notify, reminder_is_due

        now = utcnow_naive()
        today = datetime.combine(now.date(), datetime.min.time())
        sent = 0
        preferences = StudentPreference.query.all()
        for preference in preferences:
            student = db.session.get(User, preference.student_id)
            if not student or not student.is_active_account or not reminder_is_due(preference, now):
                continue
            already_sent = Notification.query.filter(
                Notification.user_id == student.id,
                Notification.kind == "study_reminder",
                Notification.created_at >= today,
            ).first()
            if already_sent:
                continue
            notify(
                student,
                "study_reminder",
                "Keep your learning goal moving",
                f"Your weekly goal is {preference.weekly_goal_minutes} focused minutes. "
                "Open a module resource or ask a genuine academic question when you are ready.",
                target_url="/learning-insights",
                optional_email=True,
            )
            sent += 1
        db.session.commit()
        print(f"Sent {sent} study reminder notification(s).")


    @app.cli.command("create-curriculum-admin")
    @click.option("--email", required=True, help="Sign-in email for the administrator.")
    @click.option("--name", "full_name", required=True, help="Administrator's full name.")
    @click.password_option(help="At least 12 characters.")
    def create_curriculum_admin(email, full_name, password):
        """Create or promote a curriculum administrator (audited)."""
        from biblion.audit import record_audit
        from biblion.models import User

        email = email.strip().lower()
        if len(password) < 12:
            raise click.ClickException("Use a password of at least 12 characters.")
        user = User.query.filter_by(email=email).first()
        if user is None:
            user = User(full_name=full_name.strip(), email=email, username=email.split("@")[0][:80],
                        role="admin", account_status="active", is_active_account=True)
            db.session.add(user)
            previous = None
        else:
            previous = user.role
            user.role = "admin"
            user.account_status = "active"
            user.is_active_account = True
        user.department_id = None
        user.set_password(password)
        db.session.flush()
        record_audit("role.changed", "User", target_id=user.id, target_label=user.full_name,
                     details={"from": previous, "to": "admin", "via": "cli"})
        db.session.commit()
        click.echo(f"{user.email} is now a curriculum administrator.")
