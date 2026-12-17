"""
Todo lo que este módulo NO expone, el agente no puede hacerlo.
No hay ningún método "raw request" ni JQL libre.
"""
import re
from datetime import datetime, time

import requests

from .adf import adf_to_markdown, markdown_to_adf
from .config import Config

_ISSUE_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]*-\d+$")

# Nombre de estado que puede ir dentro de la JQL fija: letras (con tildes),
# dígitos, espacios y poca puntuación. Sin comillas ni barras invertidas, así
# que entre comillas no puede romper la query.
_STATUS_NAME_RE = re.compile(r"^[\w][\w .()/-]{0,59}$")

# Las etiquetas de Jira no admiten espacios.
_LABEL_RE = re.compile(r"^[^\s]{1,255}$")

# Etiqueta que va entre comillas en la JQL de search_tasks: además de lo de
# _LABEL_RE, sin comillas ni barras invertidas, que romperían la query.
_SEARCH_LABEL_RE = re.compile(r'[^\s"\\]{1,255}')

# Texto libre para `text ~ "..."`: letras (con tildes), dígitos, espacios y
# poca puntuación. Sin comillas ni barras invertidas (romperían la JQL) ni
# caracteres especiales de Lucene (+ - ! ( ) { } [ ] ^ ~ * ? : / & |).
_SEARCH_TEXT_RE = re.compile(r"[\w][\w .,']{0,99}")
SEARCH_TEXT_MAX_LEN = 100

# search_tasks: valores cerrados de `assignee` y su cláusula JQL fija.
_ASSIGNEE_CLAUSES = {
    "any": None,
    "me": "assignee = currentUser()",
    "unassigned": "assignee IS EMPTY",
    "others": "assignee IS NOT EMPTY AND assignee != currentUser()",
}
SEARCH_MAX_RESULTS = 50

# Duración de un worklog: "2h", "45m", "1h 30m", "1.5h". Sin días ni
# semanas a propósito: en Jira dependen de la config del sitio (1d = 8h o
# no), y así el preview muestra exactamente lo que se guarda.
_DURATION_PART_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*([hm])")
_DURATION_RE = re.compile(r"^\s*(?:\d+(?:[.,]\d+)?\s*[hm]\s*)+$")
# Tope por entrada para cazar errores tipo "30h" en vez de "3h".
MAX_WORKLOG_SECONDS = 12 * 3600

# Jira usa ids numéricos para los worklogs.
_WORKLOG_ID_RE = re.compile(r"^\d{1,20}$")

# list_task_history: como mucho los últimos HISTORY_MAX_CHANGES cambios (cada
# uno puede tocar varios campos), en páginas de 100, el máximo de Jira. Los
# valores largos (p. ej. descripciones) se recortan a HISTORY_MAX_VALUE_LEN.
HISTORY_MAX_CHANGES = 500
_HISTORY_PAGE_SIZE = 100
HISTORY_MAX_VALUE_LEN = 300
# Filtro `fields`: id (status, customfield_10016) o nombre (Story Points).
_HISTORY_FIELD_RE = re.compile(r"[\w][\w .()-]{0,59}")
_HISTORY_MAX_FIELDS = 20

# Por defecto Jira resta lo apuntado de la estimación restante: igual que
# al apuntar horas desde la web, así que el equipo no nota diferencia.
_ADJUST_ESTIMATE = {"adjustEstimate": "auto"}


class JiraError(Exception):
    pass


def validate_issue_key(key: str, expected_project: str) -> None:
    if not _ISSUE_KEY_RE.match(key):
        raise JiraError(f"issue key con formato inválido: {key!r}")
    if not key.startswith(f"{expected_project}-"):
        raise JiraError(f"{key} no pertenece al proyecto {expected_project}")


def validate_status_name(name: str) -> None:
    if not isinstance(name, str) or not _STATUS_NAME_RE.match(name):
        raise JiraError(f"nombre de estado con formato inválido: {name!r}")


def validate_labels(labels: list[str]) -> None:
    for label in labels:
        if not isinstance(label, str) or not _LABEL_RE.match(label):
            raise JiraError(f"etiqueta inválida: {label!r} (sin espacios, 1-255 caracteres)")


def validate_search_text(text: str) -> None:
    if not isinstance(text, str) or not _SEARCH_TEXT_RE.fullmatch(text):
        raise JiraError(
            f"texto de búsqueda inválido: {text!r} (letras, dígitos, espacios y . , ' "
            f"— sin comillas, barras ni símbolos; máximo {SEARCH_TEXT_MAX_LEN} caracteres)"
        )


def validate_search_labels(labels: list[str]) -> None:
    for label in labels:
        if not isinstance(label, str) or not _SEARCH_LABEL_RE.fullmatch(label):
            raise JiraError(
                f"etiqueta inválida para buscar: {label!r} (sin espacios, comillas ni barras invertidas)"
            )


def parse_duration(text: str) -> int:
    """'1h 30m' -> 5400. Lanza JiraError si el formato no es válido, si da
    menos de un minuto o si pasa de MAX_WORKLOG_SECONDS."""
    if not isinstance(text, str) or not _DURATION_RE.match(text.lower()):
        raise JiraError(f"duración con formato inválido: {text!r} (usa '2h', '45m' o '1h 30m')")
    seconds = 0
    for amount, unit in _DURATION_PART_RE.findall(text.lower()):
        seconds += round(float(amount.replace(",", ".")) * (3600 if unit == "h" else 60))
    if seconds < 60:
        raise JiraError(f"duración demasiado corta: {text!r} (mínimo 1m)")
    if seconds > MAX_WORKLOG_SECONDS:
        raise JiraError(
            f"duración demasiado larga: {text!r} (máximo {format_duration(MAX_WORKLOG_SECONDS)} por entrada)"
        )
    return seconds


def format_duration(seconds: int) -> str:
    """5400 -> '1h 30m'."""
    hours, minutes = divmod(round(seconds / 60), 60)
    return " ".join(part for part in (f"{hours}h" if hours else "", f"{minutes}m" if minutes else "") if part) or "0m"


def parse_started(text: str | None, now: datetime | None = None) -> str:
    """Fecha de inicio de un worklog en el formato que pide Jira. Acepta
    'YYYY-MM-DD' (se toma a las 09:00) o 'YYYY-MM-DDTHH:MM', en hora local
    si no trae zona. Sin valor, ahora. No admite fechas futuras."""
    now = now or datetime.now().astimezone()
    if text is None:
        started = now
    else:
        try:
            started = datetime.fromisoformat(text)
        except (TypeError, ValueError):
            raise JiraError(f"fecha con formato inválido: {text!r} (usa 'YYYY-MM-DD' o 'YYYY-MM-DDTHH:MM')")
        if len(text) == 10:
            started = datetime.combine(started.date(), time(9, 0))
        if started.tzinfo is None:
            started = started.replace(tzinfo=now.tzinfo)
        if started > now:
            raise JiraError(f"la fecha no puede ser futura: {text!r}")
    return started.strftime("%Y-%m-%dT%H:%M:%S.000%z")


def validate_worklog_id(worklog_id: str) -> str:
    worklog_id = str(worklog_id)
    if not _WORKLOG_ID_RE.match(worklog_id):
        raise JiraError(f"worklog_id inválido: {worklog_id!r}")
    return worklog_id


def _transition_destination(transition: dict) -> str:
    """Nombre del estado al que lleva una transición (Jira lo manda en `to`)."""
    return (transition.get("to") or {}).get("name") or transition["name"]


def validate_target_status(status: str, cfg: Config) -> None:
    """Aplica JIRA_ALLOWED_STATUSES si está configurada. Los estados que fija
    quien despliega (in_progress/selected) se permiten siempre."""
    if not cfg.jira_allowed_statuses:
        return
    allowed = {s.lower() for s in (*cfg.jira_allowed_statuses, cfg.in_progress_status, cfg.selected_status)}
    if status.lower() not in allowed:
        raise JiraError(
            f"estado no permitido: {status!r}. Permitidos: "
            f"{sorted({*cfg.jira_allowed_statuses, cfg.in_progress_status, cfg.selected_status})}"
        )


def _text_to_adf(text: str) -> dict:
    return {
        "type": "doc",
        "version": 1,
        "content": [
            {
                "type": "paragraph",
                "content": [{"type": "text", "text": text}] if text else [],
            }
        ],
    }


def _adf_to_text(node: dict) -> str:
    """Extrae texto plano de un documento ADF. Suficiente para mostrar
    comentarios al agente; no intenta preservar formato (listas, menciones,
    enlaces, etc. se aplanan a su texto)."""
    if node.get("type") == "text":
        return node.get("text", "")
    if node.get("type") == "mention":
        return node.get("attrs", {}).get("text", "")

    parts = [_adf_to_text(child) for child in node.get("content", [])]
    text = "".join(parts)
    if node.get("type") == "paragraph":
        text += "\n"
    return text


def validate_history_fields(fields: list[str] | None) -> set[str] | None:
    """Campos por los que filtrar el historial, en minúsculas. None = todos."""
    if fields is None:
        return None
    if (
        not isinstance(fields, list)
        or not 1 <= len(fields) <= _HISTORY_MAX_FIELDS
        or not all(isinstance(f, str) and _HISTORY_FIELD_RE.fullmatch(f.strip()) for f in fields)
    ):
        raise JiraError(
            f"fields inválido: {fields!r} (lista de 1 a {_HISTORY_MAX_FIELDS} ids o nombres "
            "de campo, p. ej. ['status'])"
        )
    return {f.strip().casefold() for f in fields}


def _short_value(value: str | None) -> str | None:
    if value is None or len(value) <= HISTORY_MAX_VALUE_LEN:
        return value
    return value[:HISTORY_MAX_VALUE_LEN] + "…"


def _compact_attachment(a: dict) -> dict:
    return {
        "id": a.get("id"),
        "filename": a.get("filename"),
        "size": a.get("size"),
        "mime_type": a.get("mimeType"),
        "author": (a.get("author") or {}).get("displayName"),
        "created": a.get("created"),
    }


def _prepend_mentions(doc: dict, account_ids: list[str]) -> None:
    """Pone menciones a `account_ids` al principio del documento: dentro
    del primer párrafo si el comentario empieza por uno, o en un párrafo
    propio si empieza por otra cosa (título, lista, código...)."""
    inline: list[dict] = []
    for account_id in account_ids:
        if inline:
            inline.append({"type": "text", "text": " "})
        inline.append({"type": "mention", "attrs": {"id": account_id}})
    blocks = doc["content"]
    if blocks and blocks[0]["type"] == "paragraph":
        rest = blocks[0].get("content") or []
        blocks[0]["content"] = [*inline, {"type": "text", "text": " "}, *rest] if rest else inline
    else:
        blocks.insert(0, {"type": "paragraph", "content": inline})


class JiraClient:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._account_id: str | None = None

    def _headers(self) -> dict:
        return {"Authorization": self.cfg.auth_header, "Content-Type": "application/json"}

    def _current_account_id(self) -> str:
        if self._account_id is None:
            resp = requests.get(
                f"{self.cfg.jira_api_base}/rest/api/3/myself",
                headers=self._headers(),
                timeout=15,
            )
            if not resp.ok:
                raise JiraError(f"no pude identificar al usuario actual: {resp.status_code}")
            self._account_id = resp.json()["accountId"]
        return self._account_id

    def _get_issue_fields(self, issue_key: str, fields: list[str]) -> dict:
        """Lee los campos indicados de un issue del proyecto configurado.

        Además de validar el formato de la clave, comprueba el proyecto en la
        respuesta: Jira sigue redirigiendo claves antiguas de issues movidos a
        otro proyecto (PROJ-1 -> OTRO-7), así que el prefijo no basta."""
        validate_issue_key(issue_key, self.cfg.project_key)
        resp = requests.get(
            f"{self.cfg.jira_api_base}/rest/api/3/issue/{issue_key}",
            headers=self._headers(),
            params={"fields": ",".join([*fields, "project"])},
            timeout=15,
        )
        if not resp.ok:
            raise JiraError(f"no pude leer {issue_key}: {resp.status_code}")

        body = resp.json()
        project = (body["fields"].get("project") or {}).get("key")
        if project != self.cfg.project_key:
            raise JiraError(
                f"{issue_key} se ha movido a {body.get('key')} (proyecto {project}), "
                f"fuera del proyecto {self.cfg.project_key}"
            )
        if body.get("key", issue_key) != issue_key:
            raise JiraError(f"{issue_key} ahora es {body['key']}: usa la clave actual")
        return body["fields"]

    def assert_assigned_to_me(self, issue_key: str) -> None:
        """Lanza JiraError si el issue no está asignado al usuario del token."""
        assignee = self._get_issue_fields(issue_key, ["assignee"]).get("assignee")
        if assignee is None or assignee.get("accountId") != self._current_account_id():
            who = assignee["displayName"] if assignee else "nadie (sin asignar)"
            raise JiraError(
                f"{issue_key} no está asignada a ti (asignada a: {who}). "
                "Asígnatela antes de empezarla (assign_task si está sin asignar)."
            )

    def assign_to_me(self, issue_key: str) -> dict:
        """Asigna el issue al usuario del token, y SOLO si está sin asignar.
        No acepta otro destinatario a propósito: no hay forma de asignar a
        terceros ni de quitarle una tarea a quien ya la tiene.

        Límite conocido: Jira no tiene asignación condicional, así que entre
        la lectura y el PUT queda una ventana (de milisegundos) en la que, si
        otra persona se la asigna justo entonces, el PUT la pisaría. Releer
        después no lo detecta (ya saldrías tú), así que no se intenta."""
        assignee = self._get_issue_fields(issue_key, ["assignee"]).get("assignee")
        me = self._current_account_id()
        if assignee is not None:
            if assignee.get("accountId") == me:
                return {"issue_key": issue_key, "already_assigned": True}
            raise JiraError(
                f"{issue_key} ya está asignada a {assignee.get('displayName')}. "
                "Solo puedo asignarte tareas que estén sin asignar."
            )

        resp = requests.put(
            f"{self.cfg.jira_api_base}/rest/api/3/issue/{issue_key}/assignee",
            headers=self._headers(),
            json={"accountId": me},
            timeout=15,
        )
        if not resp.ok:
            raise JiraError(f"Jira {resp.status_code} al asignar {issue_key}: {resp.text}")
        return {"issue_key": issue_key, "assigned": True}

    def get_issue(self, issue_key: str) -> dict:
        fields = self._get_issue_fields(
            issue_key, ["summary", "description", "status", "assignee", "labels", "parent", "attachment"]
        )
        description, unsupported = adf_to_markdown(fields.get("description"))
        assignee = fields.get("assignee")
        parent = fields.get("parent")
        return {
            "key": issue_key,
            "url": f"{self.cfg.jira_site_url}/browse/{issue_key}",
            "summary": fields.get("summary", ""),
            "description": description,
            "description_unsupported": unsupported,
            "status": (fields.get("status") or {}).get("name"),
            "assignee": assignee.get("displayName") if assignee else None,
            "labels": fields.get("labels") or [],
            "parent": (
                {"key": parent["key"], "summary": parent.get("fields", {}).get("summary")}
                if parent
                else None
            ),
            "attachments": [_compact_attachment(a) for a in fields.get("attachment") or []],
        }

    def update_issue(
        self,
        issue_key: str,
        summary: str | None = None,
        description: str | None = None,
        add_labels: list[str] | None = None,
        remove_labels: list[str] | None = None,
    ) -> None:
        """Edita resumen y/o descripción (markdown) y añade/quita etiquetas
        sin tocar las demás. Requiere que el llamante ya haya confirmado —
        esta función no pregunta nada, solo ejecuta."""
        validate_issue_key(issue_key, self.cfg.project_key)
        validate_labels([*(add_labels or []), *(remove_labels or [])])
        fields = {}
        if summary is not None:
            fields["summary"] = summary
        if description is not None:
            fields["description"] = markdown_to_adf(description)
        label_ops = [{"add": l} for l in add_labels or []] + [{"remove": l} for l in remove_labels or []]
        if not fields and not label_ops:
            raise JiraError("nada que actualizar")

        payload = {}
        if fields:
            payload["fields"] = fields
        if label_ops:
            payload["update"] = {"labels": label_ops}
        resp = requests.put(
            f"{self.cfg.jira_api_base}/rest/api/3/issue/{issue_key}",
            headers=self._headers(),
            json=payload,
            timeout=15,
        )
        if not resp.ok:
            raise JiraError(f"Jira {resp.status_code} al actualizar {issue_key}: {resp.text}")

    def create_issue(
        self,
        summary: str,
        description: str,
        issue_type: str,
        labels: list[str] | None = None,
        parent_key: str | None = None,
    ) -> dict:
        """Crea un issue. Requiere que el llamante ya haya confirmado —
        esta función no pregunta nada, solo ejecuta."""
        validate_labels(labels or [])
        payload = {
            "fields": {
                "project": {"key": self.cfg.project_key},
                "summary": summary,
                "description": markdown_to_adf(description),
                "issuetype": {"name": issue_type},
                "labels": labels or [],
            }
        }
        if parent_key:
            payload["fields"]["parent"] = {"key": parent_key}
        resp = requests.post(
            f"{self.cfg.jira_api_base}/rest/api/3/issue",
            headers=self._headers(),
            json=payload,
            timeout=15,
        )
        if not resp.ok:
            raise JiraError(f"Jira {resp.status_code} al crear issue: {resp.text}")

        body = resp.json()
        key = body["key"]
        return {"key": key, "url": f"{self.cfg.jira_site_url}/browse/{key}"}

    def list_my_tasks(self, statuses: list[str] | None = None) -> list[dict]:
        """Mis tareas abiertas en el proyecto configurado, opcionalmente solo
        en los estados indicados."""
        return self._search_open("assignee = currentUser()", statuses)

    def list_unassigned_tasks(self, statuses: list[str] | None = None) -> list[dict]:
        """Tareas sin asignar y abiertas en el proyecto configurado,
        opcionalmente solo en los estados indicados."""
        return self._search_open("assignee IS EMPTY", statuses)

    def search_tasks(
        self,
        text: str | None = None,
        assignee: str = "any",
        statuses: list[str] | None = None,
        labels: list[str] | None = None,
        include_done: bool = False,
    ) -> list[dict]:
        """Tareas del proyecto configurado de cualquier persona, con filtros
        opcionales. La JQL se monta aquí: lo que entra de fuera son valores
        cerrados (`assignee`, `include_done`) o validados sin comillas
        (texto, estados, etiquetas), que van entre comillas."""
        if assignee not in _ASSIGNEE_CLAUSES:
            raise JiraError(f"assignee inválido: {assignee!r} (usa uno de {sorted(_ASSIGNEE_CLAUSES)})")
        clauses = []
        if _ASSIGNEE_CLAUSES[assignee]:
            clauses.append(_ASSIGNEE_CLAUSES[assignee])
        if text is not None:
            validate_search_text(text)
            clauses.append(f'text ~ "{text}"')
        jql = self._build_jql(clauses, statuses, include_done, labels)
        issues = self._search(jql, "summary,status,labels,assignee,updated", SEARCH_MAX_RESULTS)
        return [
            {
                **self._compact_task(i),
                "assignee": (i["fields"].get("assignee") or {}).get("displayName"),
                "updated": i["fields"].get("updated"),
            }
            for i in issues
        ]

    def _search_open(self, assignee_clause: str, statuses: list[str] | None) -> list[dict]:
        jql = self._build_jql([assignee_clause], statuses, include_done=False)
        return [self._compact_task(i) for i in self._search(jql, "summary,status,labels")]

    def _build_jql(
        self,
        clauses: list[str],
        statuses: list[str] | None,
        include_done: bool,
        labels: list[str] | None = None,
    ) -> str:
        """La JQL es fija; lo único que entra de fuera son cláusulas montadas
        aquí y nombres de estado y etiquetas ya validados (sin comillas), que
        van entre comillas en un `IN`."""
        parts = [f"project = {self.cfg.project_key}", *clauses]
        if not include_done:
            parts.append("statusCategory != Done")
        if statuses:
            for st in statuses:
                validate_status_name(st)
            parts.append("status IN (" + ", ".join(f'"{st}"' for st in statuses) + ")")
        if labels:
            validate_search_labels(labels)
            parts.append("labels IN (" + ", ".join(f'"{l}"' for l in labels) + ")")
        return " AND ".join(parts) + " ORDER BY updated DESC"

    def _search(self, jql: str, fields: str, max_results: int | None = None) -> list[dict]:
        params = {"jql": jql, "fields": fields}
        if max_results is not None:
            params["maxResults"] = max_results
        resp = requests.get(
            f"{self.cfg.jira_api_base}/rest/api/3/search/jql",
            headers=self._headers(),
            params=params,
            timeout=15,
        )
        if not resp.ok:
            raise JiraError(f"Jira {resp.status_code}: {resp.text}")
        return resp.json().get("issues", [])

    @staticmethod
    def _compact_task(issue: dict) -> dict:
        return {
            "key": issue["key"],
            "summary": issue["fields"]["summary"],
            "status": issue["fields"]["status"]["name"],
            "labels": issue["fields"].get("labels") or [],
        }

    def transition_issue(self, issue_key: str, target_status: str) -> None:
        """`target_status` puede ser el nombre de la transición o el del
        estado al que lleva: en muchos workflows no coinciden (ej. la
        transición 'Devolver a X' lleva al estado 'X'). Si coincide con el
        nombre de una transición, gana esa. La allowlist se aplica al estado
        al que lleva de verdad, no al texto recibido."""
        validate_issue_key(issue_key, self.cfg.project_key)

        url = f"{self.cfg.jira_api_base}/rest/api/3/issue/{issue_key}/transitions"
        resp = requests.get(url, headers=self._headers(), timeout=15)
        if not resp.ok:
            raise JiraError(f"no pude leer transiciones de {issue_key}: {resp.status_code}")

        transitions = resp.json().get("transitions", [])
        wanted = target_status.lower()
        target = next((t for t in transitions if t["name"].lower() == wanted), None) or next(
            (t for t in transitions if _transition_destination(t).lower() == wanted), None
        )
        if target is None:
            available = [f"{t['name']} → {_transition_destination(t)}" for t in transitions]
            raise JiraError(
                f"no encuentro la transición ni el estado '{target_status}' "
                f"para {issue_key}. Disponibles (transición → estado): {available}"
            )
        validate_target_status(_transition_destination(target), self.cfg)

        resp = requests.post(
            url,
            headers=self._headers(),
            json={"transition": {"id": target["id"]}},
            timeout=15,
        )
        if not resp.ok:
            raise JiraError(f"fallo al transicionar {issue_key}: {resp.status_code}")

    def get_comments(self, issue_key: str) -> list[dict]:
        validate_issue_key(issue_key, self.cfg.project_key)

        resp = requests.get(
            f"{self.cfg.jira_api_base}/rest/api/3/issue/{issue_key}/comment",
            headers=self._headers(),
            params={"orderBy": "created"},
            timeout=15,
        )
        if not resp.ok:
            raise JiraError(f"no pude leer comentarios de {issue_key}: {resp.status_code}")

        comments = resp.json().get("comments", [])
        return [
            {
                "author": c["author"]["displayName"],
                "created": c["created"],
                "body": _adf_to_text(c["body"]).strip(),
            }
            for c in comments
        ]

    def _changelog_page(self, issue_key: str, start_at: int) -> dict:
        resp = requests.get(
            f"{self.cfg.jira_api_base}/rest/api/3/issue/{issue_key}/changelog",
            headers=self._headers(),
            params={"startAt": start_at, "maxResults": _HISTORY_PAGE_SIZE},
            timeout=15,
        )
        if not resp.ok:
            raise JiraError(f"no pude leer el historial de {issue_key}: {resp.status_code}")
        return resp.json()

    def get_history(self, issue_key: str, fields: list[str] | None = None) -> dict:
        """Historial de cambios de un issue, del más antiguo al más nuevo:
        una entrada por campo cambiado. Si hay más de HISTORY_MAX_CHANGES
        cambios, se quedan los más recientes y `truncated` es True."""
        wanted = validate_history_fields(fields)
        self._get_issue_fields(issue_key, [])

        # Jira devuelve el changelog del más antiguo al más nuevo. Si hay más
        # cambios que el tope, se empieza más adelante para quedarse con los
        # últimos, que suelen ser los que importan.
        page = self._changelog_page(issue_key, 0)
        total = page.get("total", 0)
        start = max(0, total - HISTORY_MAX_CHANGES)
        if start:
            page = self._changelog_page(issue_key, start)

        histories: list[dict] = []
        for _ in range(HISTORY_MAX_CHANGES // _HISTORY_PAGE_SIZE + 1):
            values = page.get("values", [])
            histories.extend(values)
            if page.get("isLast", True) or not values or len(histories) >= HISTORY_MAX_CHANGES:
                break
            page = self._changelog_page(issue_key, start + len(histories))
        histories = histories[:HISTORY_MAX_CHANGES]

        entries = []
        for h in histories:
            author = (h.get("author") or {}).get("displayName")
            for item in h.get("items", []):
                field, field_id = item.get("field"), item.get("fieldId")
                if wanted is not None and not (
                    (field or "").casefold() in wanted or (field_id or "").casefold() in wanted
                ):
                    continue
                entries.append(
                    {
                        "change_id": h.get("id"),
                        "author": author,
                        "created": h.get("created"),
                        "field": field,
                        "field_id": field_id,
                        "from": _short_value(item.get("fromString")),
                        "to": _short_value(item.get("toString")),
                    }
                )
        return {
            "issue_key": issue_key,
            "entries": entries,
            "total_changes": total,
            "truncated": start > 0 or len(histories) < total,
        }

    def _find_user(self, issue_key: str, name: str) -> dict:
        """Busca a una persona por nombre (o parte) entre quienes pueden ver
        `issue_key`. Solo personas activas, no apps. Tiene que salir una:
        si salen varias y ninguna se llama exactamente así, falla y dice
        cuáles hay, para que el usuario elija."""
        query = name.strip()
        if not query:
            raise JiraError("mention no admite nombres vacíos")
        resp = requests.get(
            f"{self.cfg.jira_api_base}/rest/api/3/user/viewissue/search",
            headers=self._headers(),
            params={"issueKey": issue_key, "query": query, "maxResults": 20},
            timeout=15,
        )
        if resp.status_code in (401, 403):
            raise JiraError(
                f"Jira {resp.status_code} al buscar usuarios: probablemente al "
                "token le falta el scope read:jira-user (lo necesita mention)."
            )
        if not resp.ok:
            raise JiraError(f"no pude buscar usuarios para {issue_key}: {resp.status_code}")

        people = [
            u
            for u in resp.json()
            if u.get("active", True) and u.get("accountType", "atlassian") == "atlassian"
        ]
        exact = [u for u in people if (u.get("displayName") or "").lower() == query.lower()]
        if len(exact) == 1:
            people = exact
        if not people:
            raise JiraError(f"no encuentro a nadie que se llame '{query}' y pueda ver {issue_key}")
        if len(people) > 1:
            names = ", ".join(u.get("displayName") or "?" for u in people)
            raise JiraError(
                f"'{query}' coincide con varias personas: {names}. "
                "Pregunta al usuario cuál es y usa su nombre completo."
            )
        return {"name": people[0].get("displayName"), "account_id": people[0]["accountId"]}

    def resolve_mentions(self, issue_key: str, names: list[str] | None) -> list[dict]:
        """Traduce nombres a personas de Jira ({name, account_id}), en el
        mismo orden y sin repetir. Solo lectura."""
        validate_issue_key(issue_key, self.cfg.project_key)
        found: dict[str, dict] = {}
        for name in names or []:
            person = self._find_user(issue_key, name)
            found.setdefault(person["account_id"], person)
        return list(found.values())

    def add_comment(
        self,
        issue_key: str,
        body: str,
        mention_me: bool = False,
        mention: list[str] | None = None,
    ) -> dict:
        """Añade un comentario. Requiere que el llamante ya haya confirmado —
        esta función no pregunta nada, solo ejecuta. Con `mention_me`, el
        comentario empieza mencionando al usuario del gateway; con
        `mention`, a esas personas (buscadas por nombre en Jira)."""
        validate_issue_key(issue_key, self.cfg.project_key)
        others = [p["account_id"] for p in self.resolve_mentions(issue_key, mention)]

        adf = markdown_to_adf(body)
        account_ids = ([self._current_account_id()] if mention_me else []) + others
        if account_ids:
            _prepend_mentions(adf, list(dict.fromkeys(account_ids)))

        resp = requests.post(
            f"{self.cfg.jira_api_base}/rest/api/3/issue/{issue_key}/comment",
            headers=self._headers(),
            json={"body": adf},
            timeout=15,
        )
        if not resp.ok:
            raise JiraError(f"Jira {resp.status_code} al comentar {issue_key}: {resp.text}")

        comment = resp.json()
        return {
            "id": comment["id"],
            "url": f"{self.cfg.jira_site_url}/browse/{issue_key}?focusedCommentId={comment['id']}",
        }

    # --- worklogs (tiempo dedicado) -------------------------------------------
    #
    # Se puede apuntar tiempo en cualquier issue del proyecto, pero solo se
    # pueden editar o borrar las entradas propias: la autoría se comprueba
    # contra el usuario del token antes de tocar nada.

    def _compact_worklog(self, w: dict) -> dict:
        author = w.get("author") or {}
        return {
            "id": w["id"],
            "author": author.get("displayName"),
            "mine": author.get("accountId") == self._current_account_id(),
            "started": w.get("started"),
            "time_spent": format_duration(w.get("timeSpentSeconds", 0)),
            "time_spent_seconds": w.get("timeSpentSeconds", 0),
            "comment": _adf_to_text(w["comment"]).strip() if w.get("comment") else "",
        }

    def list_worklogs(self, issue_key: str) -> list[dict]:
        self._get_issue_fields(issue_key, [])
        resp = requests.get(
            f"{self.cfg.jira_api_base}/rest/api/3/issue/{issue_key}/worklog",
            headers=self._headers(),
            timeout=15,
        )
        if not resp.ok:
            raise JiraError(f"no pude leer el tiempo apuntado en {issue_key}: {resp.status_code}")
        return [self._compact_worklog(w) for w in resp.json().get("worklogs", [])]

    def get_my_worklog(self, issue_key: str, worklog_id: str) -> dict:
        """Lee un worklog y lanza JiraError si no es del usuario del token."""
        worklog_id = validate_worklog_id(worklog_id)
        self._get_issue_fields(issue_key, [])
        resp = requests.get(
            f"{self.cfg.jira_api_base}/rest/api/3/issue/{issue_key}/worklog/{worklog_id}",
            headers=self._headers(),
            timeout=15,
        )
        if not resp.ok:
            raise JiraError(f"no pude leer el worklog {worklog_id} de {issue_key}: {resp.status_code}")
        worklog = self._compact_worklog(resp.json())
        if not worklog["mine"]:
            raise JiraError(
                f"el worklog {worklog_id} de {issue_key} es de {worklog['author']}. "
                "Solo puedes editar o borrar tus propias entradas."
            )
        return worklog

    def add_worklog(self, issue_key: str, seconds: int, started: str, comment: str = "") -> dict:
        """Apunta tiempo. Requiere que el llamante ya haya confirmado —
        esta función no pregunta nada, solo ejecuta."""
        self._get_issue_fields(issue_key, [])
        payload = {"timeSpentSeconds": seconds, "started": started}
        if comment:
            payload["comment"] = _text_to_adf(comment)
        resp = requests.post(
            f"{self.cfg.jira_api_base}/rest/api/3/issue/{issue_key}/worklog",
            headers=self._headers(),
            params=_ADJUST_ESTIMATE,
            json=payload,
            timeout=15,
        )
        if not resp.ok:
            raise JiraError(f"Jira {resp.status_code} al apuntar tiempo en {issue_key}: {resp.text}")
        return {"id": resp.json()["id"]}

    def update_worklog(
        self,
        issue_key: str,
        worklog_id: str,
        seconds: int | None = None,
        started: str | None = None,
        comment: str | None = None,
    ) -> None:
        """Corrige un worklog propio. Requiere que el llamante ya haya
        confirmado — esta función no pregunta nada, solo ejecuta."""
        worklog_id = validate_worklog_id(worklog_id)
        self.get_my_worklog(issue_key, worklog_id)
        payload = {}
        if seconds is not None:
            payload["timeSpentSeconds"] = seconds
        if started is not None:
            payload["started"] = started
        if comment is not None:
            payload["comment"] = _text_to_adf(comment)
        if not payload:
            raise JiraError("nada que actualizar")
        resp = requests.put(
            f"{self.cfg.jira_api_base}/rest/api/3/issue/{issue_key}/worklog/{worklog_id}",
            headers=self._headers(),
            params=_ADJUST_ESTIMATE,
            json=payload,
            timeout=15,
        )
        if not resp.ok:
            raise JiraError(f"Jira {resp.status_code} al corregir el worklog {worklog_id}: {resp.text}")

    def delete_worklog(self, issue_key: str, worklog_id: str) -> None:
        """Borra un worklog propio. Requiere que el llamante ya haya
        confirmado — esta función no pregunta nada, solo ejecuta."""
        worklog_id = validate_worklog_id(worklog_id)
        self.get_my_worklog(issue_key, worklog_id)
        resp = requests.delete(
            f"{self.cfg.jira_api_base}/rest/api/3/issue/{issue_key}/worklog/{worklog_id}",
            headers=self._headers(),
            params=_ADJUST_ESTIMATE,
            timeout=15,
        )
        if not resp.ok:
            raise JiraError(f"Jira {resp.status_code} al borrar el worklog {worklog_id}: {resp.text}")

    # --- adjuntos ----------------------------------------------------------------

    def add_attachments(self, issue_key: str, files: list[tuple[str, bytes, str]]) -> list[dict]:
        """Sube ficheros (nombre, contenido, tipo MIME) a un issue. Requiere
        que el llamante ya haya confirmado — esta función no pregunta nada,
        solo ejecuta. No lee del disco: el contenido lo da el llamante."""
        self._get_issue_fields(issue_key, [])

        resp = requests.get(
            f"{self.cfg.jira_api_base}/rest/api/3/attachment/meta",
            headers=self._headers(),
            timeout=15,
        )
        if not resp.ok:
            raise JiraError(f"no pude leer la config de adjuntos de Jira: {resp.status_code}")
        meta = resp.json()
        if not meta.get("enabled"):
            raise JiraError("los adjuntos están desactivados en este Jira")
        limit = meta.get("uploadLimit")
        for name, content, _ in files:
            if limit and len(content) > limit:
                raise JiraError(f"{name} ocupa {len(content)} bytes, más que el límite de Jira ({limit})")

        # Sin Content-Type: requests lo pone con el boundary del multipart.
        # X-Atlassian-Token es obligatoria en este endpoint (protección XSRF).
        resp = requests.post(
            f"{self.cfg.jira_api_base}/rest/api/3/issue/{issue_key}/attachments",
            headers={
                "Authorization": self.cfg.auth_header,
                "Accept": "application/json",
                "X-Atlassian-Token": "no-check",
            },
            files=[("file", (name, content, mime)) for name, content, mime in files],
            timeout=60,
        )
        if not resp.ok:
            raise JiraError(f"Jira {resp.status_code} al adjuntar en {issue_key}: {resp.text}")
        return [_compact_attachment(a) for a in resp.json()]
