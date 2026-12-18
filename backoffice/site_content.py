from dataclasses import dataclass

from django.db import models
from django.forms import ModelForm
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from frontoffice.models import (
    ContactSubject,
    HomeSlide,
    Partner,
    ServiceHighlight,
    SocialLink,
    TeamMember,
    Testimonial,
)

from .forms import (
    ContactSubjectForm,
    HomeSlideForm,
    PartnerForm,
    ServiceHighlightForm,
    SocialLinkForm,
    TeamMemberForm,
    TestimonialForm,
)


@dataclass(frozen=True)
class SettingsSection:
    slug: str
    title: object
    description: object
    fields: tuple[str, ...]
    public_route: str

    @property
    def public_url(self):
        return reverse(self.public_route)


SITE_SETTINGS_FIELDSETS = (
    SettingsSection(
        "business",
        _("Business details"),
        _("Shared contact, address and map information."),
        (
            "company_name",
            "public_email",
            "primary_phone",
            "secondary_phone",
            "address_line_1",
            "address_line_2",
            "maps_embed_url",
            "directions_url",
        ),
        "frontoffice:contact_us",
    ),
    SettingsSection(
        "opening-hours",
        _("Opening hours"),
        _("Write the customer-facing schedule in both languages."),
        ("weekday_hours_pt", "weekday_hours_en", "weekend_hours_pt", "weekend_hours_en"),
        "frontoffice:contact_us",
    ),
    SettingsSection(
        "homepage-services",
        _("Services heading"),
        _("Heading above the service cards."),
        (
            "home_services_eyebrow_pt",
            "home_services_eyebrow_en",
            "home_services_title_pt",
            "home_services_title_en",
            "home_services_subtitle_pt",
            "home_services_subtitle_en",
        ),
        "frontoffice:home",
    ),
    SettingsSection(
        "homepage-testimonials",
        _("Testimonials heading"),
        _("Heading above testimonials and care principles."),
        (
            "home_testimonials_eyebrow_pt",
            "home_testimonials_eyebrow_en",
            "home_testimonials_title_pt",
            "home_testimonials_title_en",
            "home_testimonials_subtitle_pt",
            "home_testimonials_subtitle_en",
        ),
        "frontoffice:home",
    ),
    SettingsSection(
        "about",
        _("Intro, history and facilities"),
        _("Story, facility and team headings."),
        (
            "about_eyebrow_pt",
            "about_eyebrow_en",
            "about_title_pt",
            "about_title_en",
            "about_subtitle_pt",
            "about_subtitle_en",
            "about_history_title_pt",
            "about_history_title_en",
            "about_history_pt",
            "about_history_en",
            "facility_title_pt",
            "facility_title_en",
            "facility_description_pt",
            "facility_description_en",
            "team_title_pt",
            "team_title_en",
            "team_subtitle_pt",
            "team_subtitle_en",
        ),
        "frontoffice:about_us",
    ),
    SettingsSection(
        "contact-page",
        _("Contact page introduction"),
        _("Introduction and appointment notice."),
        (
            "contact_eyebrow_pt",
            "contact_eyebrow_en",
            "contact_title_pt",
            "contact_title_en",
            "contact_subtitle_pt",
            "contact_subtitle_en",
            "contact_visit_notice_pt",
            "contact_visit_notice_en",
        ),
        "frontoffice:contact_us",
    ),
    SettingsSection(
        "pricing",
        _("Pricing page introduction"),
        _("Introduction above the live catalog."),
        (
            "pricing_eyebrow_pt",
            "pricing_eyebrow_en",
            "pricing_title_pt",
            "pricing_title_en",
            "pricing_subtitle_pt",
            "pricing_subtitle_en",
        ),
        "frontoffice:pricing",
    ),
)


SETTINGS_BY_SLUG = {section.slug: section for section in SITE_SETTINGS_FIELDSETS}


@dataclass(frozen=True)
class ContentCollection:
    slug: str
    model: type[models.Model]
    form_class: type[ModelForm]
    title: object
    singular: object
    description: object
    public_route: str = "frontoffice:home"
    fragment: str = ""
    preview_fields: tuple[str, str] | None = None

    @property
    def public_url(self):
        url = reverse(self.public_route)
        return f"{url}#{self.fragment}" if self.fragment else url


CONTENT_COLLECTIONS = (
    ContentCollection(
        slug="slides",
        model=HomeSlide,
        form_class=HomeSlideForm,
        title=_("Carousels"),
        singular=_("carousel slide"),
        description=_("Manage the main and benefits carousel images, text and actions."),
        preview_fields=("title", "description"),
    ),
    ContentCollection(
        slug="services",
        model=ServiceHighlight,
        form_class=ServiceHighlightForm,
        title=_("Featured services"),
        singular=_("service card"),
        description=_("Choose the service cards shown on the homepage."),
        fragment="our-services",
        preview_fields=("title", "description"),
    ),
    ContentCollection(
        slug="testimonials",
        model=Testimonial,
        form_class=TestimonialForm,
        title=_("Testimonials and care principles"),
        singular=_("testimonial or care principle"),
        description=_("Publish real testimonials or the principles that guide the team."),
        fragment="care-principles",
        preview_fields=("headline", "body"),
    ),
    ContentCollection(
        slug="team",
        model=TeamMember,
        form_class=TeamMemberForm,
        title=_("Team"),
        singular=_("team member"),
        description=_("Keep the public team presentation and photographs current."),
        public_route="frontoffice:about_us",
        preview_fields=("name", "description"),
    ),
    ContentCollection(
        slug="partners",
        model=Partner,
        form_class=PartnerForm,
        title=_("Partners"),
        singular=_("partner"),
        description=_("Manage the trusted organizations shown in the footer."),
    ),
    ContentCollection(
        slug="social-links",
        model=SocialLink,
        form_class=SocialLinkForm,
        title=_("Social links"),
        singular=_("social link"),
        description=_("Manage the official social profiles linked from the website."),
    ),
    ContentCollection(
        slug="contact-subjects",
        model=ContactSubject,
        form_class=ContactSubjectForm,
        title=_("Contact subjects"),
        singular=_("contact subject"),
        description=_("Control the translated reasons available in the contact form."),
        public_route="frontoffice:contact_us",
    ),
)

CONTENT_COLLECTIONS_BY_SLUG = {collection.slug: collection for collection in CONTENT_COLLECTIONS}


def get_content_collection(slug):
    return CONTENT_COLLECTIONS_BY_SLUG.get(slug)


# The site uses one shared settings row and several existing content collections.
# Keep navigation tied to the pages customers actually visit.
SITE_AREAS = (
    (
        "home",
        _("Home"),
        "icons/home.html",
        "frontoffice:home",
        ("slides", "services", "homepage-services", "testimonials", "homepage-testimonials"),
    ),
    (
        "about",
        _("About us"),
        "icons/team.html",
        "frontoffice:about_us",
        ("about", "team"),
    ),
    (
        "contact",
        _("Contacts and hours"),
        "icons/contact.html",
        "frontoffice:contact_us",
        ("business", "opening-hours", "contact-page", "contact-subjects"),
    ),
    (
        "footer",
        _("Footer"),
        "icons/frame.html",
        "frontoffice:home",
        ("partners", "social-links"),
    ),
    (
        "pricing",
        _("Prices"),
        "icons/tag.html",
        "frontoffice:pricing",
        ("pricing",),
    ),
)


def public_site_areas():
    for slug, title, icon, public_route, item_slugs in SITE_AREAS:
        items = []
        for item_slug in item_slugs:
            collection = get_content_collection(item_slug)
            if collection:
                name, description = collection.title, collection.description
                url = reverse("backoffice:site_content_collection", args=(item_slug,))
            else:
                section = SETTINGS_BY_SLUG[item_slug]
                name, description = section.title, section.description
                url = reverse("backoffice:site_settings_section", args=(item_slug,))
            items.append({"title": name, "description": description, "url": url})
        yield {
            "slug": slug,
            "title": title,
            "icon": icon,
            "public_url": reverse(public_route),
            "items": items,
        }
