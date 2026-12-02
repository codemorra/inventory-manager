import { and, asc, eq, isNull, max } from "drizzle-orm";
import { inventoryFields } from "../db/schema.js";
import type { AppDatabase } from "../db/types.js";

/**
 * Creates a repository for managing inventory fields.
 * @param db - The application's database connection.
 * @returns An object with methods to list, find, compute the next position, create, update, and tombstone inventory fields.
 */
export function createFieldRepository(db: AppDatabase) {
  const activeInventory = (inventoryId: string) =>
    and(
      eq(inventoryFields.inventoryId, inventoryId),
      isNull(inventoryFields.deletedAt),
    );
  const activeField = (inventoryId: string, fieldId: string) =>
    and(activeInventory(inventoryId), eq(inventoryFields.id, fieldId));
  return {
    list: (inventoryId: string) =>
      db
        .select()
        .from(inventoryFields)
        .where(activeInventory(inventoryId))
        .orderBy(asc(inventoryFields.position), asc(inventoryFields.id))
        .all(),
    find: (inventoryId: string, fieldId: string) =>
      db
        .select()
        .from(inventoryFields)
        .where(activeField(inventoryId, fieldId))
        .get(),
    // Existing positions can have gaps after deletions.
    nextPosition: (inventoryId: string) =>
      (db
        .select({ position: max(inventoryFields.position) })
        .from(inventoryFields)
        .where(activeInventory(inventoryId))
        .get()?.position ?? -1) + 1,
    create: (data: typeof inventoryFields.$inferInsert) =>
      db.insert(inventoryFields).values(data).returning().get(),
    update: (
      inventoryId: string,
      fieldId: string,
      changes: {
        name?: string;
        position?: number;
        isRequired?: boolean;
        isSortable?: boolean;
        reuseDeletedIds?: boolean;
      },
    ) =>
      db
        .update(inventoryFields)
        .set(changes)
        .where(activeField(inventoryId, fieldId))
        .returning()
        .get(),
    tombstone: (
      inventoryId: string,
      fieldId: string,
      deletedAt = new Date().toISOString(),
    ) =>
      db
        .update(inventoryFields)
        .set({ name: "", deletedAt, updatedAt: deletedAt })
        .where(activeField(inventoryId, fieldId))
        .run(),
  };
}
