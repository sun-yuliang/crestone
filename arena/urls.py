from functools import partial

from django.urls import path, register_converter
from django.views.generic import RedirectView

from . import agent, api, audit, forum, github, play, results, views


class PrimaryKey:
    regex = "[0-9]{1,19}"

    def to_python(self, value):
        key = int(value)
        if not 0 < key < 2**63:
            raise ValueError
        return key

    def to_url(self, value):
        return str(value)


register_converter(PrimaryKey, "pk")
handler403 = partial(views.error_page, status=403)
handler404 = partial(views.error_page, status=404)


urlpatterns = [
    path("", views.ladder, name="ladder"),
    path("play/", play.page, name="play"),
    path("play/action/", play.action, name="play_action"),
    path("games/", results.games, name="games"),
    path("games/<pk:pk>/", results.replay, name="replay"),
    path("guide/", views.guide, name="guide"),
    path("rules/", views.rules, name="rules"),
    path("forum/", forum.index, name="forum"),
    path("forum/new/", forum.compose, name="forum_new"),
    path("forum/<pk:pk>/", forum.topic, name="forum_topic"),
    path("forum/<pk:pk>/moderate/", forum.moderate, name="forum_moderate"),
    path("forum/posts/<pk:pk>/", forum.permalink, name="forum_post"),
    path("forum/posts/<pk:pk>/edit/", forum.compose, name="forum_edit"),
    path("forum/posts/<pk:pk>/delete/", forum.remove, name="forum_delete"),
    path("forum/posts/<pk:pk>/react/", forum.react, name="forum_react"),
    path("similarity/", views.similarity, name="similarity"),
    path("engine/<pk:pk>/", views.engine, name="engine"),
    path("author/<pk:pk>/", views.author, name="author"),
    path("login/", github.login, name="login"),
    path("login/github/", github.start, name="github_start"),
    path("login/github/callback/", github.callback, name="github_callback"),
    path("register/", RedirectView.as_view(pattern_name="login")),
    path("logout/", views.signout, name="logout"),
    path("profile/", views.profile, name="profile"),
    path("openings/", views.openings, name="openings"),
    path("admin/", views.administration, name="administration"),
    path("admin/audit/", audit.dashboard, name="audit"),
    path("presence/", audit.presence, name="presence"),
    path("banner/", views.banner, name="banner"),
    path("devices/<uuid:pk>/approve/", agent.approve, name="approve"),
    path("devices/<uuid:pk>/revoke/", agent.revoke, name="revoke"),
    path("api/v2/devices/", agent.start, name="pair_device"),
    path("agent.txt", views.spec, name="spec"),
    path("broadcasts/", views.broadcasts, name="broadcasts"),
    path("studio/", views.studio, name="studio"),
    path("submit/", views.submit, name="submit"),
    path("api/v2/submissions/", agent.submissions, name="agent_submissions"),
    path("api/v2/submissions/<pk:pk>/", agent.submissions, name="agent_submission"),
    path("download/<pk:pk>/", views.download, name="download"),
    path("queue/claim/", api.take),
    path("queue/play/poll/", play.poll),
    path("queue/play/package/<pk:version>/", play.package),
    path("queue/<pk:pk>/package/<pk:version>/", api.package),
    path("queue/leases/", api.leases),
    path("queue/<pk:pk>/result/", api.result),
]
