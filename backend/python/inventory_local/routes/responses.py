"""Public JSON projections, ported from ``backend/src/routes/responses.ts``.

Key order follows the TypeScript responses; internal columns such as hashes,
purge flags and automatic ID high-water marks are never exposed.
"""

from inventory_domain.records import Attachment, Field, Group, Inventory, Item, Option, Template, ViewPreference


def group_response(group: Group) -> dict:
    return {"id": group.id, "name": group.name, "created_at": group.created_at, "updated_at": group.updated_at}


def inventory_response(inventory: Inventory) -> dict:
    return {
        "id": inventory.id,
        "name": inventory.name,
        "description": inventory.description,
        "group_id": inventory.group_id,
        "configuration_revision": inventory.configuration_revision,
        "created_at": inventory.created_at,
        "updated_at": inventory.updated_at,
    }


def template_response(template: Template) -> dict:
    return {
        "id": template.id,
        "name": template.name,
        "description": template.description,
        "revision": template.revision,
        "fields": list(template.fields),
        "created_at": template.created_at,
        "updated_at": template.updated_at,
    }


def configuration_response(inventory: Inventory, fields: list[Field]) -> dict:
    """Project the editor's consistent view of an inventory and its fields."""
    return {"inventory": inventory_response(inventory), "fields": [field_response(field) for field in fields]}


def option_response(option: Option) -> dict:
    return {
        "id": option.id,
        "field_id": option.field_id,
        "name": option.name,
        "position": option.position,
        "created_at": option.created_at,
        "updated_at": option.updated_at,
    }


def field_response(field: Field) -> dict:
    return {
        "id": field.id,
        "inventory_id": field.inventory_id,
        "name": field.name,
        "field_type": field.field_type,
        "max_length": field.max_length,
        "is_required": field.is_required,
        "is_sortable": field.is_sortable,
        "reuse_deleted_ids": field.reuse_deleted_ids,
        "options": [option_response(option) for option in field.options],
        "position": field.position,
        "created_at": field.created_at,
        "updated_at": field.updated_at,
    }


def attachment_response(attachment: Attachment) -> dict:
    return {
        "id": attachment.id,
        "inventory_id": attachment.inventory_id,
        "field_id": attachment.field_id,
        "item_id": attachment.item_id,
        "filename": attachment.filename,
        "media_type": attachment.media_type,
        "byte_size": attachment.byte_size,
        "created_at": attachment.created_at,
        "updated_at": attachment.updated_at,
    }


def item_response(item: Item) -> dict:
    """Include the ``attachments`` key only for rows with claimed files."""
    response: dict = {"id": item.id, "inventory_id": item.inventory_id, "revision": item.revision}
    if item.attachments:
        response["attachments"] = [attachment_response(file) for file in item.attachments]
    response["values"] = [
        {
            "id": value.id,
            "field_id": value.field_id,
            "value": value.value,
            "created_at": value.created_at,
            "updated_at": value.updated_at,
        }
        for value in item.values
    ]
    response["created_at"] = item.created_at
    response["updated_at"] = item.updated_at
    return response


def view_response(view: ViewPreference) -> dict:
    return {"inventory_id": view.inventory_id, "revision": view.revision, "preferences": view.preferences}
