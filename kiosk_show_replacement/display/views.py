"""
Display views for the Kiosk.show Replacement application.

This module handles the core display functionality for kiosk devices including:
- Display registration and auto-discovery
- Resolution detection and management
- Slideshow rendering and playback
- Display heartbeat and status monitoring
- Default slideshow assignment logic

Designed for reliability on kiosk hardware with minimal JavaScript dependencies.
"""

from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple, Union, cast

from flask import (
    Blueprint,
    current_app,
    jsonify,
    render_template,
    request,
)
from werkzeug.wrappers import Response

from ..auth.decorators import is_authenticated
from ..models import Display, Slideshow, SlideshowItem, db

# Import SSE broadcasting functions
try:
    from ..api.v1 import broadcast_display_update
except ImportError:
    # SSE not available, define no-op function
    def broadcast_display_update(
        display: Display,
        event_type: str,
        additional_data: Optional[Dict[Any, Any]] = None,
    ) -> int:
        return 0


# Create the display blueprint
display_bp = Blueprint(
    "display",
    __name__,
    url_prefix="/display",
    template_folder="../templates/display",
)


@display_bp.route("/")
def index() -> str:
    """Main display interface landing page."""
    return render_template("display/index.html")


@display_bp.route("/<string:display_name>/info")
def display_info(display_name: str) -> str:
    """Display information and status page."""
    display = get_or_create_display(display_name)
    update_display_heartbeat(display)

    slideshow = get_display_slideshow(display)
    slides = get_slideshow_items(slideshow.id) if slideshow else []
    slides_data = [slide.to_dict() for slide in slides]

    return render_template(
        "display/index.html",
        display=display,
        slideshow=slideshow,
        slides=slides_data,
        now=datetime.now(timezone.utc),
    )


@display_bp.route("/<string:display_name>")
def display_interface(display_name: str) -> Union[str, Response]:
    """
    Main display interface for a specific display.

    Handles display registration, slideshow assignment, and rendering.
    """
    # Get or create display
    display = get_or_create_display(display_name)

    # Update heartbeat
    update_display_heartbeat(display)

    # Get assigned slideshow or default
    slideshow = get_display_slideshow(display)

    if not slideshow:
        # No slideshow available - show configuration page
        return render_template(
            "display/configure.html",
            display=display,
            available_slideshows=get_available_slideshows(),
        )

    # Get slideshow items
    slides = get_slideshow_items(slideshow.id)

    if not slides:
        # No slides in slideshow - show empty state
        return render_template(
            "display/no_content.html",
            display=display,
            slideshow=slideshow,
        )

    # Log display activity
    current_app.logger.info(
        "Display slideshow rendered",
        extra={
            "display_id": display.id,
            "display_name": display.name,
            "slideshow_id": slideshow.id,
            "slideshow_name": slideshow.name,
            "slide_count": len(slides),
            "action": "slideshow_render",
        },
    )

    # Convert slides to JSON-serializable format
    slides_data = [slide.to_dict() for slide in slides]

    # Render slideshow display
    return render_template(
        "display/slideshow.html",
        display=display,
        slideshow=slideshow,
        slides=slides_data,
    )


@display_bp.route("/<string:display_name>/heartbeat", methods=["POST"])
def update_heartbeat(display_name: str) -> Union[Response, Tuple[Response, int]]:
    """
    Update display heartbeat and resolution information.

    Expected JSON payload:
    {
        "resolution": {"width": 1920, "height": 1080},
        "user_agent": "Browser info",
        "timestamp": "ISO timestamp"
    }
    """
    try:
        # Parse JSON data with error handling
        try:
            data = request.get_json() or {}
        except Exception:
            # Invalid JSON
            return jsonify({"status": "error", "message": "Invalid JSON data"}), 400

        # Get or create display
        display = get_or_create_display(display_name)

        # A logged-in user previewing the display page (e.g. the admin UI's
        # "View Display" link) is not the kiosk checking in; leave the
        # display's state untouched so the preview neither overwrites its IP
        # nor makes an offline display look online.
        if is_authenticated():
            return jsonify({"status": "success", "preview": True})

        # Check if display was previously offline
        was_online = display.is_online

        # Update heartbeat timestamp and the IP address the display checked in from
        display.last_seen_at = datetime.now(timezone.utc)
        display.ip_address = request.remote_addr

        # Update resolution if provided (handle both direct fields and resolution object)  # noqa: E501
        width = data.get("width")
        height = data.get("height")

        # Also check for resolution object format
        resolution = data.get("resolution")
        if resolution and isinstance(resolution, dict):
            width = width or resolution.get("width")
            height = height or resolution.get("height")

        # Update resolution fields if provided
        resolution_changed = False
        if width is not None and display.resolution_width != int(width):
            display.resolution_width = int(width)
            resolution_changed = True
        if height is not None and display.resolution_height != int(height):
            display.resolution_height = int(height)
            resolution_changed = True

        # Update user agent if provided
        user_agent = data.get("user_agent")
        if user_agent:
            # Store in a display metadata field if we add one later
            pass

        db.session.commit()

        # Check if display came online and broadcast SSE event
        is_now_online = display.is_online
        if not was_online and is_now_online:
            # Display came online
            broadcast_display_update(
                display,
                "status_changed",
                {
                    "status": "online",
                    "came_online_at": display.last_seen_at.isoformat(),
                    "resolution_changed": resolution_changed,
                },
            )
        elif resolution_changed:
            # Resolution changed while online
            broadcast_display_update(
                display,
                "configuration_changed",
                {
                    "resolution_width": display.resolution_width,
                    "resolution_height": display.resolution_height,
                    "change_type": "resolution",
                },
            )

        current_app.logger.debug(
            "Display heartbeat updated",
            extra={
                "display_id": display.id,
                "display_name": display.name,
                "resolution": f"{display.resolution_width}x{display.resolution_height}",
                "action": "heartbeat_update",
            },
        )

        return jsonify(
            {"status": "success", "timestamp": display.last_seen_at.isoformat()}
        )

    except Exception as e:
        current_app.logger.error(
            "Failed to update display heartbeat",
            extra={
                "display_name": display_name,
                "error": str(e),
                "action": "heartbeat_error",
            },
        )
        return jsonify({"status": "error", "message": str(e)}), 500


@display_bp.route("/<string:display_name>/status")
def display_status(display_name: str) -> Union[Response, Tuple[Response, int]]:
    """Get current display status and configuration."""
    display = Display.query.filter_by(name=display_name).first()

    if not display:
        # Auto-create the display if it doesn't exist
        display = get_or_create_display(display_name)

    slideshow = get_display_slideshow(display)

    status_data = {
        "name": display.name,
        "online": display.is_online,
        "resolution": {
            "width": display.resolution_width,
            "height": display.resolution_height,
        },
        "last_seen_at": (
            display.last_seen_at.isoformat() if display.last_seen_at else None
        ),
        "slideshow": slideshow.to_dict(include_items=True) if slideshow else None,
        "created_at": display.created_at.isoformat(),
    }

    return jsonify(status_data)


@display_bp.route("/<string:display_name>/slideshow/current")
def current_slideshow(display_name: str) -> Union[Response, Tuple[Response, int]]:
    """Get current slideshow data for a display (for AJAX updates)."""
    display = Display.query.filter_by(name=display_name).first()

    if not display:
        return jsonify({"error": "Display not found"}), 404

    slideshow = get_display_slideshow(display)

    if not slideshow:
        return jsonify({"slideshow": None, "slides": []})

    slides = get_slideshow_items(slideshow.id)

    return jsonify(
        {
            "slideshow": slideshow.to_dict(),
            "slides": [slide.to_dict() for slide in slides],
            "display": {
                "id": display.id,
                "name": display.name,
                "resolution": {
                    "width": display.resolution_width,
                    "height": display.resolution_height,
                },
            },
        }
    )


@display_bp.route("/<string:display_name>/assign/<int:slideshow_id>", methods=["POST"])
def assign_slideshow(
    display_name: str, slideshow_id: int
) -> Union[Response, Tuple[Response, int]]:
    """Assign a slideshow to a display."""
    try:
        display = get_or_create_display(display_name)
        slideshow = Slideshow.query.get_or_404(slideshow_id)

        # Update display assignment
        display.current_slideshow_id = slideshow.id
        db.session.commit()

        current_app.logger.info(
            "Slideshow assigned to display",
            extra={
                "display_id": display.id,
                "display_name": display.name,
                "slideshow_id": slideshow.id,
                "slideshow_name": slideshow.name,
                "action": "slideshow_assignment",
            },
        )

        return jsonify(
            {
                "status": "success",
                "display_name": display.name,
                "slideshow_name": slideshow.name,
            }
        )

    except Exception as e:
        current_app.logger.error(
            "Failed to assign slideshow to display",
            extra={
                "display_name": display_name,
                "slideshow_id": slideshow_id,
                "error": str(e),
                "action": "assignment_error",
            },
        )
        return jsonify({"status": "error", "message": str(e)}), 500


@display_bp.route("/slideshow/<int:slideshow_id>")
def display_slideshow(slideshow_id: int) -> Union[str, Response]:
    """
    Display a specific slideshow for preview/testing purposes.

    This creates a temporary display for previewing slideshows.
    """
    # Get the slideshow
    slideshow = Slideshow.query.get_or_404(slideshow_id)

    if not slideshow.is_active:
        return render_template(
            "display/no_content.html",
            display=None,
            slideshow=slideshow,
        )

    # Get slideshow items
    slides = get_slideshow_items(slideshow.id)

    if not slides:
        # No slides in slideshow - show empty state
        return render_template(
            "display/no_content.html",
            display=None,
            slideshow=slideshow,
        )

    # Create a temporary display object for preview
    preview_display = type(
        "PreviewDisplay",
        (),
        {
            "id": 0,
            "name": "Preview",
            "location": "Preview Mode",
            "is_active": True,
            "current_slideshow_id": slideshow.id,
        },
    )()

    # Convert slides to JSON-serializable format
    slides_data = [slide.to_dict() for slide in slides]

    # Render slideshow display
    return render_template(
        "display/slideshow.html",
        display=preview_display,
        slideshow=slideshow,
        slides=slides_data,
    )


@display_bp.route("/<string:display_name>/slideshow/<int:slideshow_id>")
def display_slideshow_for_display(
    display_name: str, slideshow_id: int
) -> Union[str, Response]:
    """
    Display a specific slideshow on a specific display.

    This is used for testing and preview purposes where you want to see
    how a slideshow would look on a particular display.
    """
    # Get or create the display
    display = get_or_create_display(display_name)

    # Get the slideshow
    slideshow = Slideshow.query.get_or_404(slideshow_id)

    if not slideshow.is_active:
        return render_template(
            "display/no_content.html",
            display=display,
            slideshow=slideshow,
        )

    # Get slideshow items
    slides = get_slideshow_items(slideshow.id)

    if not slides:
        # No slides in slideshow - show empty state
        return render_template(
            "display/no_content.html",
            display=display,
            slideshow=slideshow,
        )

    current_app.logger.info(
        "Display slideshow rendered",
        extra={
            "display_name": display.name,
            "slideshow_id": slideshow.id,
            "slideshow_name": slideshow.name,
            "slide_count": len(slides),
            "action": "slideshow_render",
        },
    )

    return render_template(
        "display/slideshow.html",
        display=display,
        slideshow=slideshow,
        slides=[slide.to_dict() for slide in slides],
    )


# Helper Functions


def get_or_create_display(display_name: str) -> Display:
    """
    Get existing display or create new one with auto-registration.

    Implements display auto-registration on first connection as per Milestone 4.
    """
    display = cast(
        Optional[Display], Display.query.filter_by(name=display_name).first()
    )

    if not display:
        # Auto-register new display
        display = Display(
            name=display_name,
            location=f"Auto-registered: {display_name}",
            resolution_width=None,  # No default resolution, will be set by heartbeat
            resolution_height=None,
            heartbeat_interval=30,  # 30 seconds default
            is_active=True,
            owner_id=None,  # No owner initially (supports nullable owner enhancement)
        )

        db.session.add(display)
        db.session.commit()

        current_app.logger.info(
            "New display auto-registered",
            extra={
                "display_id": display.id,
                "display_name": display.name,
                "action": "auto_registration",
            },
        )

    return display


def update_display_heartbeat(display: Display) -> None:
    """
    Update display last_seen_at timestamp and client IP address.

    Skipped when the request comes from a logged-in user session, since that
    is an admin previewing the display rather than the kiosk checking in.
    """
    if is_authenticated():
        return
    display.last_seen_at = datetime.now(timezone.utc)
    display.ip_address = request.remote_addr
    db.session.commit()


def get_display_slideshow(display: Display) -> Optional[Slideshow]:
    """
    Get the slideshow assigned to a display.

    Priority:
    1. Display-specific assignment (current_slideshow_id)
    2. Default slideshow (is_default=True)
    3. None
    """
    # Check for specific assignment
    if display.current_slideshow_id:
        slideshow = cast(
            Optional[Slideshow], db.session.get(Slideshow, display.current_slideshow_id)
        )
        if slideshow and slideshow.is_active:
            return slideshow

    # Fall back to default slideshow
    default_slideshow = cast(
        Optional[Slideshow],
        Slideshow.query.filter_by(is_default=True, is_active=True).first(),
    )
    if default_slideshow:
        # Auto-assign default slideshow to display
        display.current_slideshow_id = default_slideshow.id
        db.session.commit()

        current_app.logger.info(
            "Default slideshow auto-assigned to display",
            extra={
                "display_id": display.id,
                "display_name": display.name,
                "slideshow_id": default_slideshow.id,
                "slideshow_name": default_slideshow.name,
                "action": "default_assignment",
            },
        )

        return default_slideshow

    return None


def get_slideshow_items(slideshow_id: int) -> list[SlideshowItem]:
    """Get active slideshow items in order."""
    return cast(
        list[SlideshowItem],
        (
            SlideshowItem.query.filter_by(slideshow_id=slideshow_id, is_active=True)
            .order_by(SlideshowItem.order_index)
            .all()
        ),
    )


def get_available_slideshows() -> list[Slideshow]:
    """Get all available active slideshows for display assignment."""
    return cast(
        list[Slideshow],
        Slideshow.query.filter_by(is_active=True).order_by(Slideshow.name).all(),
    )
