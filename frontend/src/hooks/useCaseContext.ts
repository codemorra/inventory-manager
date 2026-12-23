import { useMemo } from "react";
import { useTranslation } from "react-i18next";
import { caseDocuments, type CaseContext } from "../components/syncCases";
import type { SyncCase } from "../types/sync";

/**
 * Name and format the values of one conflict in the current language.
 * @param entry The stored conflict.
 * @returns The context for the conflict presentation helpers.
 */
export function useCaseContext(entry: SyncCase): CaseContext {
  const { t, i18n } = useTranslation();
  const locale = i18n.resolvedLanguage ?? "en";
  const documents = useMemo(() => caseDocuments(entry), [entry]);
  return { documents, t, locale };
}
