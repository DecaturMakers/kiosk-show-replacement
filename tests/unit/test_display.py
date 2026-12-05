"""
Tests for display views and functionality.

Tests the core display interface including registration, slideshow assignment,
resolution detection, heartbeat monitoring, and slideshow rendering.
"""

import json
from datetime import datetime, timedelta, timezone

import pytest
from flask import Flask
from werkzeug.middleware.proxy_fix import ProxyFix

from kiosk_show_replacement.app import apply_proxy_fix
from kiosk_show_replacement.models import Display, Slideshow, SlideshowItem, db


class TestDisplayRegistration:
    """Test display auto-registration functionality."""

    def test_display_auto_registration(self, client):
        """Test that displays are automatically registered on first connection."""
        display_name = "test-kiosk-01"
        response = client.get(f"/display/{display_name}")

        assert response.status_code == 200

        # Verify display was created in database
        display = Display.query.filter_by(name=display_name).first()
        assert display is not None
        assert display.name == display_name
        assert display.owner_id is None  # No owner for auto-registered displays

    def test_display_resolution_detection(self, client):
        """Test resolution detection via heartbeat."""
        display_name = "test-kiosk-02"

        # First, visit display to register it
        client.get(f"/display/{display_name}")

        # Send heartbeat with resolution
        resolution_data = {"width": 1920, "height": 1080}
        response = client.post(
            f"/display/{display_name}/heartbeat",
            data=json.dumps(resolution_data),
            content_type="application/json",
        )

        assert response.status_code == 200

        # Verify resolution was stored
        display = Display.query.filter_by(name=display_name).first()
        assert display.resolution_width == 1920
        assert display.resolution_height == 1080
        assert display.last_seen_at is not None

    def test_display_heartbeat_updates_last_seen(self, client):
        """Test that heartbeat updates last_seen timestamp."""
        display_name = "test-kiosk-03"

        # Register display
        client.get(f"/display/{display_name}")
        display = Display.query.filter_by(name=display_name).first()
        original_last_seen = display.last_seen_at

        # Wait a moment and send heartbeat
        import time

        time.sleep(0.1)

        response = client.post(
            f"/display/{display_name}/heartbeat",
            data=json.dumps({"width": 1920, "height": 1080}),
            content_type="application/json",
        )

        assert response.status_code == 200

        # Verify last_seen was updated
        db.session.refresh(display)
        assert display.last_seen_at > original_last_seen


class TestDisplayIpAddress:
    """Test recording of the display's client IP address on check-in."""

    def test_page_load_records_ip_address(self, client) -> None:
        """Loading the display page records the requesting IP address."""
        display_name = "ip-kiosk-01"
        response = client.get(
            f"/display/{display_name}",
            environ_base={"REMOTE_ADDR": "192.168.10.21"},
        )
        assert response.status_code == 200

        display = Display.query.filter_by(name=display_name).first()
        assert display is not None
        assert display.ip_address == "192.168.10.21"

    def test_info_page_records_ip_address(self, client) -> None:
        """Loading the display info page records the requesting IP address."""
        display_name = "ip-kiosk-02"
        response = client.get(
            f"/display/{display_name}/info",
            environ_base={"REMOTE_ADDR": "10.0.0.5"},
        )
        assert response.status_code == 200

        display = Display.query.filter_by(name=display_name).first()
        assert display is not None
        assert display.ip_address == "10.0.0.5"

    def test_heartbeat_updates_ip_address(self, client) -> None:
        """A heartbeat from a new address replaces the stored IP address."""
        display_name = "ip-kiosk-03"
        client.get(
            f"/display/{display_name}",
            environ_base={"REMOTE_ADDR": "192.168.10.21"},
        )

        response = client.post(
            f"/display/{display_name}/heartbeat",
            data=json.dumps({"width": 1920, "height": 1080}),
            content_type="application/json",
            environ_base={"REMOTE_ADDR": "fd00:1234:5678::abcd"},
        )
        assert response.status_code == 200

        display = Display.query.filter_by(name=display_name).first()
        db.session.refresh(display)
        assert display.ip_address == "fd00:1234:5678::abcd"

    def test_admin_api_heartbeat_does_not_change_ip_address(
        self, app, auth_client
    ) -> None:
        """An admin user's API heartbeat is not the display's own address."""
        display_name = "ip-kiosk-04"
        # A separate, unauthenticated client plays the kiosk; auth_client is
        # logged in, and logged-in requests do not count as check-ins.
        app.test_client().get(
            f"/display/{display_name}",
            environ_base={"REMOTE_ADDR": "192.168.10.30"},
        )
        display = Display.query.filter_by(name=display_name).first()
        assert display is not None

        response = auth_client.post(
            f"/api/v1/displays/{display.id}/heartbeat",
            json={},
            environ_base={"REMOTE_ADDR": "192.168.99.99"},
        )
        assert response.status_code == 200

        db.session.refresh(display)
        assert display.ip_address == "192.168.10.30"

    def test_ip_address_serialized(self, client) -> None:
        """The IP address is included in to_dict and to_status_dict."""
        display_name = "ip-kiosk-05"
        client.get(
            f"/display/{display_name}",
            environ_base={"REMOTE_ADDR": "192.168.10.40"},
        )
        display = Display.query.filter_by(name=display_name).first()
        assert display is not None
        assert display.to_dict()["ip_address"] == "192.168.10.40"
        assert display.to_status_dict()["ip_address"] == "192.168.10.40"

    def test_ip_address_serialized_as_none_when_unknown(self, app) -> None:
        """A display that has never checked in serializes ip_address as None."""
        with app.app_context():
            display = Display(name="ip-kiosk-06")
            db.session.add(display)
            db.session.commit()
            assert display.to_dict()["ip_address"] is None
            assert display.to_status_dict()["ip_address"] is None


class TestLoggedInPreviewIsNotCheckIn:
    """A logged-in user viewing a display page does not count as a check-in."""

    KIOSK_IP = "192.168.10.70"
    ADMIN_IP = "192.168.99.70"

    def _kiosk_checked_in(self, app: Flask, display_name: str) -> Display:
        """Check in once from the kiosk and return the stored display."""
        app.test_client().get(
            f"/display/{display_name}",
            environ_base={"REMOTE_ADDR": self.KIOSK_IP},
        )
        display = Display.query.filter_by(name=display_name).first()
        assert display is not None
        # Make the display look long dead so a preview flipping it online
        # would be visible.
        display.last_seen_at = datetime.now(timezone.utc) - timedelta(days=1)
        db.session.commit()
        return display

    @pytest.mark.parametrize(
        "method,suffix",
        [("get", ""), ("get", "/info"), ("post", "/heartbeat")],
    )
    def test_logged_in_request_leaves_display_unchanged(
        self, app, auth_client, method: str, suffix: str
    ) -> None:
        """Logged-in page loads and heartbeats change neither IP nor last seen."""
        display_name = f"preview-kiosk{suffix.replace('/', '-')}"
        display = self._kiosk_checked_in(app, display_name)
        before_seen = display.last_seen_at
        assert not display.is_online

        kwargs = {"json": {"width": 640, "height": 480}} if method == "post" else {}
        response = getattr(auth_client, method)(
            f"/display/{display_name}{suffix}",
            environ_base={"REMOTE_ADDR": self.ADMIN_IP},
            **kwargs,
        )
        assert response.status_code == 200

        db.session.refresh(display)
        assert display.ip_address == self.KIOSK_IP
        assert display.last_seen_at == before_seen
        assert not display.is_online

    def test_logged_in_heartbeat_does_not_broadcast(
        self, app, auth_client, monkeypatch
    ) -> None:
        """A logged-in heartbeat does not send an online status SSE event."""
        import kiosk_show_replacement.display.views as views

        calls: list[str] = []
        monkeypatch.setattr(
            views,
            "broadcast_display_update",
            lambda display, event_type, data=None: calls.append(event_type) or 0,
        )
        display_name = "preview-kiosk-sse"
        self._kiosk_checked_in(app, display_name)
        response = auth_client.post(f"/display/{display_name}/heartbeat", json={})
        assert response.status_code == 200
        assert calls == []

    @pytest.mark.parametrize(
        "method,suffix",
        [("get", ""), ("get", "/info"), ("post", "/heartbeat")],
    )
    def test_unauthenticated_request_updates_display(
        self, app, method: str, suffix: str
    ) -> None:
        """Kiosk (unauthenticated) requests still update IP and last seen."""
        display_name = f"kiosk-checkin{suffix.replace('/', '-')}"
        display = self._kiosk_checked_in(app, display_name)
        before_seen = display.last_seen_at

        kwargs = {"json": {}} if method == "post" else {}
        response = getattr(app.test_client(), method)(
            f"/display/{display_name}{suffix}",
            environ_base={"REMOTE_ADDR": "192.168.10.71"},
            **kwargs,
        )
        assert response.status_code == 200

        db.session.refresh(display)
        assert display.ip_address == "192.168.10.71"
        assert display.last_seen_at > before_seen
        assert display.is_online


class TestTrustedProxyCount:
    """Test TRUSTED_PROXY_COUNT handling of X-Forwarded-For."""

    def test_forwarded_for_ignored_by_default(self, app, client) -> None:
        """With the default of 0, X-Forwarded-For is ignored."""
        assert app.config["TRUSTED_PROXY_COUNT"] == 0
        display_name = "xff-kiosk-01"
        client.get(
            f"/display/{display_name}",
            headers={"X-Forwarded-For": "203.0.113.9"},
            environ_base={"REMOTE_ADDR": "192.168.10.50"},
        )
        display = Display.query.filter_by(name=display_name).first()
        assert display is not None
        assert display.ip_address == "192.168.10.50"

    def test_forwarded_for_used_with_one_proxy(self, app) -> None:
        """With 1 trusted proxy, the right-most X-Forwarded-For entry is used."""
        original_wsgi_app = app.wsgi_app
        original_count = app.config["TRUSTED_PROXY_COUNT"]
        try:
            app.config["TRUSTED_PROXY_COUNT"] = "1"
            apply_proxy_fix(app)
            assert isinstance(app.wsgi_app, ProxyFix)
            display_name = "xff-kiosk-02"
            app.test_client().get(
                f"/display/{display_name}",
                headers={"X-Forwarded-For": "203.0.113.9, 192.168.10.60"},
                environ_base={"REMOTE_ADDR": "172.17.0.1"},
            )
            display = Display.query.filter_by(name=display_name).first()
            assert display is not None
            assert display.ip_address == "192.168.10.60"
        finally:
            app.wsgi_app = original_wsgi_app
            app.config["TRUSTED_PROXY_COUNT"] = original_count

    @pytest.mark.parametrize("bad_value", ["abc", "-1", "1.5", ""])
    def test_invalid_value_fails(self, bad_value: str) -> None:
        """A non-integer or negative value fails clearly."""
        bare_app = Flask(__name__)
        bare_app.config["TRUSTED_PROXY_COUNT"] = bad_value
        with pytest.raises(ValueError, match="TRUSTED_PROXY_COUNT"):
            apply_proxy_fix(bare_app)

    def test_zero_leaves_wsgi_app_unwrapped(self) -> None:
        """A value of 0 does not install ProxyFix."""
        bare_app = Flask(__name__)
        bare_app.config["TRUSTED_PROXY_COUNT"] = "0"
        apply_proxy_fix(bare_app)
        assert not isinstance(bare_app.wsgi_app, ProxyFix)
        assert bare_app.config["TRUSTED_PROXY_COUNT"] == 0


class TestSlideshowAssignment:
    """Test slideshow assignment logic."""

    def test_default_slideshow_assignment(self, client, sample_slideshow):
        """Test automatic assignment of default slideshow to new displays."""
        # Set slideshow as default
        sample_slideshow.is_default = True
        db.session.commit()

        display_name = "test-kiosk-04"
        response = client.get(f"/display/{display_name}")

        assert response.status_code == 200
        assert sample_slideshow.name.encode() in response.data

        # Verify assignment in database
        display = Display.query.filter_by(name=display_name).first()
        assert display.current_slideshow_id == sample_slideshow.id

    def test_no_default_shows_configuration_page(self, client):
        """Test that displays show config page when no default slideshow exists."""
        display_name = "test-kiosk-05"
        response = client.get(f"/display/{display_name}")

        assert response.status_code == 200
        assert b"Display Configuration Required" in response.data
        assert display_name.encode() in response.data

    def test_specific_slideshow_assignment_overrides_default(
        self, client, sample_slideshow
    ):
        """Test that specific slideshow assignment overrides default."""
        # Create default slideshow
        from kiosk_show_replacement.models import User

        user = User(username="testuser_override", email="testoverride@example.com")
        user.set_password("testpass")
        db.session.add(user)
        db.session.flush()

        default_slideshow = Slideshow(
            name="Default Slideshow",
            description="Default",
            owner_id=user.id,
            is_default=True,
            is_active=True,
        )
        db.session.add(default_slideshow)

        # Create display and assign specific slideshow
        display = Display(
            name="test-kiosk-06",
            owner_id=None,
            current_slideshow_id=sample_slideshow.id,
        )
        db.session.add(display)
        db.session.commit()

        response = client.get(f"/display/{display.name}")

        assert response.status_code == 200
        assert sample_slideshow.name.encode() in response.data
        assert default_slideshow.name.encode() not in response.data

    def test_empty_slideshow_shows_no_content_page(self, client, sample_slideshow):
        """Test that empty slideshows show no content page."""
        # Remove all slides from slideshow
        SlideshowItem.query.filter_by(slideshow_id=sample_slideshow.id).delete()
        sample_slideshow.is_default = True
        db.session.commit()

        display_name = "test-kiosk-07"
        response = client.get(f"/display/{display_name}")

        assert response.status_code == 200
        assert b"No Content Available" in response.data
        assert sample_slideshow.name.encode() in response.data


class TestSlideshowRendering:
    """Test slideshow rendering and display."""

    def test_slideshow_rendering_with_slides(self, client, sample_slideshow_with_items):
        """Test that slideshows with content render properly."""
        slideshow, items = sample_slideshow_with_items
        slideshow.is_default = True
        db.session.commit()

        display_name = "test-kiosk-08"
        response = client.get(f"/display/{display_name}")

        assert response.status_code == 200
        assert slideshow.name.encode() in response.data
        assert b"SlideshowPlayer" in response.data

        # Check that slide data is included
        for item in items:
            assert item.content_type.encode() in response.data

    def test_slideshow_includes_resolution_detection(
        self, client, sample_slideshow_with_items
    ):
        """Test that slideshow includes resolution detection JavaScript."""
        slideshow, _ = sample_slideshow_with_items
        slideshow.is_default = True
        db.session.commit()

        display_name = "test-kiosk-09"
        response = client.get(f"/display/{display_name}")

        assert response.status_code == 200
        assert b"screen.width" in response.data
        assert b"screen.height" in response.data
        assert b"sendHeartbeat" in response.data

    def test_slideshow_content_types_rendered(self, client, sample_user):
        """Test that different content types are rendered correctly."""
        # Create slideshow with different content types
        slideshow = Slideshow(
            name="Mixed Content",
            owner_id=sample_user.id,
            is_default=True,
            is_active=True,
        )
        db.session.add(slideshow)
        db.session.flush()

        # Add different content types
        items = [
            SlideshowItem(
                slideshow_id=slideshow.id,
                content_type="image",
                content_url="https://example.com/image.jpg",
                display_duration=5,
                order_index=1,
            ),
            SlideshowItem(
                slideshow_id=slideshow.id,
                content_type="video",
                content_url="https://example.com/video.mp4",
                display_duration=10,
                order_index=2,
            ),
            SlideshowItem(
                slideshow_id=slideshow.id,
                content_type="url",
                content_url="https://example.com",
                display_duration=15,
                order_index=3,
            ),
            SlideshowItem(
                slideshow_id=slideshow.id,
                content_type="text",
                content_text="Sample text content",
                display_duration=8,
                order_index=4,
            ),
        ]
        db.session.add_all(items)
        db.session.commit()

        display_name = "test-kiosk-10"
        response = client.get(f"/display/{display_name}")

        assert response.status_code == 200

        # Check that all content types are handled
        assert b"case 'image'" in response.data
        assert b"case 'video'" in response.data
        assert b"case 'url'" in response.data
        assert b"case 'text'" in response.data


class TestDisplayStatus:
    """Test display status and monitoring functionality."""

    def test_display_status_endpoint(self, client):
        """Test display status endpoint returns correct information."""
        display_name = "test-kiosk-11"

        # Register display and send heartbeat
        client.get(f"/display/{display_name}")
        client.post(
            f"/display/{display_name}/heartbeat",
            data=json.dumps({"width": 1920, "height": 1080}),
            content_type="application/json",
        )

        response = client.get(f"/display/{display_name}/status")

        assert response.status_code == 200
        data = response.get_json()

        assert data["name"] == display_name
        assert data["resolution"]["width"] == 1920
        assert data["resolution"]["height"] == 1080
        assert data["online"] is True
        assert "last_seen_at" in data

    def test_offline_display_status(self, client):
        """Test that displays are marked offline after timeout."""
        display_name = "test-kiosk-12"

        # Create display with old last_seen_at timestamp
        display = Display(
            name=display_name,
            owner_id=None,
            last_seen_at=datetime.now(timezone.utc) - timedelta(minutes=10),
        )
        db.session.add(display)
        db.session.commit()

        response = client.get(f"/display/{display_name}/status")

        assert response.status_code == 200
        data = response.get_json()
        assert data["online"] is False

    def test_display_info_page(self, client, sample_slideshow_with_items):
        """Test display info page shows correct information."""
        slideshow, items = sample_slideshow_with_items
        display_name = "test-kiosk-13"

        # Create display with slideshow assignment
        display = Display(
            name=display_name,
            owner_id=None,
            current_slideshow_id=slideshow.id,
            resolution_width=1920,
            resolution_height=1080,
            last_seen_at=datetime.now(timezone.utc),
        )
        db.session.add(display)
        db.session.commit()

        response = client.get(f"/display/{display_name}/info")

        assert response.status_code == 200
        assert display_name.encode() in response.data
        assert slideshow.name.encode() in response.data
        assert b"1920" in response.data
        assert b"1080" in response.data
        assert b"Online" in response.data


class TestErrorHandling:
    """Test error handling and resilience."""

    def test_invalid_heartbeat_data(self, client):
        """Test handling of invalid heartbeat data."""
        display_name = "test-kiosk-14"

        # Register display first
        client.get(f"/display/{display_name}")

        # Send invalid JSON
        response = client.post(
            f"/display/{display_name}/heartbeat",
            data="invalid json",
            content_type="application/json",
        )

        assert response.status_code == 400

    def test_missing_display_graceful_handling(self, client):
        """Test that missing displays are handled gracefully."""
        response = client.get("/display/nonexistent-display/status")

        # Should create the display and return status
        assert response.status_code == 200

        # Verify display was created
        display = Display.query.filter_by(name="nonexistent-display").first()
        assert display is not None

    def test_inactive_slideshow_not_rendered(self, client):
        """Test that inactive slideshows are not rendered."""
        from kiosk_show_replacement.models import User

        user = User(username="testuser_inactive", email="testinactive@example.com")
        user.set_password("testpassword")
        db.session.add(user)
        db.session.flush()

        # Create inactive slideshow
        slideshow = Slideshow(
            name="Inactive Slideshow",
            owner_id=user.id,
            is_default=True,
            is_active=False,  # Inactive
        )
        db.session.add(slideshow)
        db.session.commit()

        display_name = "test-kiosk-15"
        response = client.get(f"/display/{display_name}")

        # Should show configuration page since inactive slideshow ignored
        assert response.status_code == 200
        assert b"Display Configuration Required" in response.data


class TestHeartbeatSystem:
    """Test the heartbeat and monitoring system."""

    def test_heartbeat_without_resolution(self, client):
        """Test heartbeat without resolution data."""
        display_name = "test-kiosk-16"

        # Register display
        client.get(f"/display/{display_name}")

        # Send heartbeat without resolution
        response = client.post(
            f"/display/{display_name}/heartbeat",
            data=json.dumps({}),
            content_type="application/json",
        )

        assert response.status_code == 200

        # Verify last_seen_at was updated but resolution remains None
        display = Display.query.filter_by(name=display_name).first()
        assert display.last_seen_at is not None
        assert display.resolution_width is None
        assert display.resolution_height is None

    def test_partial_resolution_data(self, client):
        """Test heartbeat with partial resolution data."""
        display_name = "test-kiosk-17"

        # Register display
        client.get(f"/display/{display_name}")

        # Send heartbeat with only width
        response = client.post(
            f"/display/{display_name}/heartbeat",
            data=json.dumps({"width": 1920}),
            content_type="application/json",
        )

        assert response.status_code == 200

        # Verify only width was stored
        display = Display.query.filter_by(name=display_name).first()
        assert display.resolution_width == 1920
        assert display.resolution_height is None

    def test_resolution_update_overwrites_previous(self, client):
        """Test that new resolution data overwrites previous values."""
        display_name = "test-kiosk-18"

        # Register display
        client.get(f"/display/{display_name}")

        # Send initial resolution
        client.post(
            f"/display/{display_name}/heartbeat",
            data=json.dumps({"width": 1920, "height": 1080}),
            content_type="application/json",
        )

        # Send updated resolution
        response = client.post(
            f"/display/{display_name}/heartbeat",
            data=json.dumps({"width": 2560, "height": 1440}),
            content_type="application/json",
        )

        assert response.status_code == 200

        # Verify resolution was updated
        display = Display.query.filter_by(name=display_name).first()
        assert display.resolution_width == 2560
        assert display.resolution_height == 1440
