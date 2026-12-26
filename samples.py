"""
Built-in sample pictures for MultiRBX. They are drawn here in code (no extra files to copy).

They are look-alike drawings, NOT screenshots of your game: fonts, colours and sizes differ, so treat them
as starting points and examples of what to crop. A picture captured from your own instance matches far better.
"""
# (id, kind, title, description)
SAMPLES = [
    ("disconnected", "disconnect", "Disconnected box", "Title and message of a lost-connection box."),
    ("kicked", "disconnect", "Kicked box", "The box shown after being kicked."),
    ("reconnect", "disconnect", "Reconnect button", "Just the button, a small tight crop."),
    ("claim", "item", "Claim button", "Green reward button."),
    ("ok", "item", "OK button", "Blue confirm button."),
    ("close", "item", "Close (X)", "Red close button of a pop-up."),
    ("play", "item", "Play button", "Large start button."),
    ("prompt_e", "key", "Press E prompt", "An interact prompt to wait for."),
    ("ready", "key", "Ready banner", "A 'READY' sign to wait for."),
    ("boss", "event", "Boss banner", "A 'BOSS SPAWNED' announcement."),
    ("rare", "event", "Rare drop line", "A chat line about a rare item."),
]
NOMINAL_W, NOMINAL_H = 1280, 720      # the window size the drawings are sized for


def of_kind(*kinds):
    return [s for s in SAMPLES if s[1] in kinds]


def title_of(sample_id):
    return next(s[2] for s in SAMPLES if s[0] == sample_id)


def render(sample_id):
    """-> BGR numpy picture."""
    import cv2
    import numpy as np

    def canvas(w, h, color):
        return np.full((h, w, 3), color, np.uint8)

    def text(img, s, cy, scale, color=(255, 255, 255), thick=2, cx=None):
        font = cv2.FONT_HERSHEY_DUPLEX
        (tw, th), _ = cv2.getTextSize(s, font, scale, thick)
        x = (img.shape[1] if cx is None else 2 * cx) // 2 - tw // 2
        cv2.putText(img, s, (x, cy + th // 2), font, scale, color, thick, cv2.LINE_AA)

    def button(w, h, fill, label, scale=0.9):
        img = canvas(w, h, (40, 40, 40))
        cv2.rectangle(img, (3, 3), (w - 4, h - 4), fill, -1)
        cv2.rectangle(img, (3, 3), (w - 4, h - 4), (255, 255, 255), 2)
        text(img, label, h // 2, scale)
        return img

    def dialog(title, line1, line2, left):
        img = canvas(400, 220, (57, 55, 57))
        text(img, title, 32, 0.9)
        cv2.line(img, (20, 60), (380, 60), (150, 150, 150), 1)
        text(img, line1, 90, 0.55, thick=1)
        text(img, line2, 118, 0.55, thick=1)
        cv2.rectangle(img, (20, 155), (190, 198), (255, 255, 255), 1)
        text(img, left, 176, 0.6, thick=1, cx=105)
        cv2.rectangle(img, (210, 155), (380, 198), (255, 255, 255), -1)
        text(img, "Reconnect", 176, 0.6, (50, 50, 50), 1, cx=295)
        return img

    if sample_id == "disconnected":
        return dialog("Disconnected", "Lost connection to the game server.", "(Error Code: 277)", "Leave")
    if sample_id == "kicked":
        return dialog("Disconnected", "You were kicked from this experience.", "(Error Code: 267)", "Leave")
    if sample_id == "reconnect":
        img = canvas(180, 50, (255, 255, 255))
        text(img, "Reconnect", 25, 0.8, (50, 50, 50), 2)
        return img
    if sample_id == "claim":
        return button(200, 64, (70, 175, 40), "CLAIM", 1.1)
    if sample_id == "ok":
        return button(160, 56, (220, 120, 30), "OK", 1.1)
    if sample_id == "close":
        img = canvas(52, 52, (50, 50, 215))
        cv2.line(img, (14, 14), (37, 37), (255, 255, 255), 6, cv2.LINE_AA)
        cv2.line(img, (37, 14), (14, 37), (255, 255, 255), 6, cv2.LINE_AA)
        return img
    if sample_id == "play":
        return button(240, 80, (60, 190, 60), "PLAY", 1.5)
    if sample_id == "prompt_e":
        img = canvas(190, 70, (35, 35, 35))
        cv2.circle(img, (38, 35), 24, (255, 255, 255), 2, cv2.LINE_AA)
        text(img, "E", 35, 0.9, cx=38)
        text(img, "Interact", 35, 0.7, thick=1, cx=125)
        return img
    if sample_id == "ready":
        return button(220, 60, (30, 170, 240), "READY!", 1.1)
    if sample_id == "boss":
        img = canvas(420, 70, (30, 20, 90))
        text(img, "BOSS SPAWNED", 35, 1.2, (60, 220, 255), 2)
        return img
    if sample_id == "rare":
        img = canvas(440, 40, (35, 35, 35))
        text(img, "[Server] A Legendary item dropped!", 20, 0.65, (90, 210, 255), 1)
        return img
    raise KeyError(sample_id)


def png_bytes(sample_id):
    import cv2
    return cv2.imencode(".png", render(sample_id))[1].tobytes()


def save(sample_id, path):
    with open(path, "wb") as f:
        f.write(png_bytes(sample_id))
    h, w = render(sample_id).shape[:2]
    return w, h


def gallery_items(*kinds):
    return [{"key": s[0], "title": s[2], "text": s[3], "png": png_bytes(s[0])} for s in of_kind(*kinds)]
