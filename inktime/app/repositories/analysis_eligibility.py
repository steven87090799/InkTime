"""Shared selection and send policy. SQL always refers to photos AS p."""

# Content decisions control automatic display. They are not an upload veto.
# Never broaden manual exclusions, unrelated quality holds or explicit privacy.
CONTENT_REASONS = (
    "screenshot", "sexualized_content", "explicit_nudity",
    "adult_media_cover", "female_glamour_portrait",
)
CONTENT_SQL = f"(p.exclusion_status='auto_excluded' AND COALESCE(p.reject_reason,'') IN {CONTENT_REASONS})"
PRIVACY_SQL = """(p.never_upload=0 AND NOT EXISTS (
    SELECT 1 FROM photos withheld WHERE withheld.sha256=p.sha256
    AND p.sha256<>'' AND withheld.never_upload=1))"""
AI_ELIGIBLE_SQL = f"""({PRIVACY_SQL} AND
    ((p.eligible=1 AND p.exclusion_status IN ('eligible','manually_restored')) OR {CONTENT_SQL}))"""


def content_only_exclusion(photo):
    return photo["exclusion_status"] == "auto_excluded" and photo["reject_reason"] in CONTENT_REASONS
