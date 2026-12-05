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
        """Tell students about files newly approved in their modules (only when there are any)."""
        from datetime import timedelta

        from biblion.models import Notification, StudentPreference, User, utcnow_naive
        from biblion.messaging.notifications import new_files_summary, notify, reminder_is_due

        now = utcnow_naive()
        today = datetime.combine(now.date(), datetime.min.time())
        sent = 0
        for preference in StudentPreference.query.all():
            student = db.session.get(User, preference.student_id)
            if not student or not student.is_active or not reminder_is_due(preference, now):
                continue
            previous = (
                Notification.query.filter_by(user_id=student.id, kind="new_files")
                .order_by(Notification.created_at.desc()).first()
            )
            if previous and previous.created_at.replace(tzinfo=None) >= today:
                continue
            window = timedelta(days=7 if preference.reminder_frequency == "weekly" else 1)
            since = max(previous.created_at.replace(tzinfo=None), now - window) if previous else now - window
            summary = new_files_summary(student, since)
            if summary is None:
                continue
            title, body = summary
            notify(student, "new_files", title, body, target_url="/dashboard", optional_email=True)
            sent += 1
        db.session.commit()
        print(f"Sent {sent} new-file summar{'y' if sent == 1 else 'ies'}.")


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
