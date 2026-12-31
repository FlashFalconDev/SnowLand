import type { Course } from '@/types/booking'

export type StaffLinkCourseNames = {
  templates?: Record<number, string>
  types?: Record<number, string>
}

type CourseNameFields = Partial<Pick<Course, 'courseTemplateId' | 'courseTemplateName' | 'courseTypeId' | 'courseTypeName'>>
type TranslateName = (scope: string, key: string, source: string) => string | undefined

function nonblankName(value: unknown): string | undefined {
  return typeof value === 'string' && value.trim() ? value : undefined
}

// Keep recovered names separate so the saved link cart can be posted verbatim.
export function staffLinkCourseName(
  course: CourseNameFields | undefined,
  siteText: TranslateName | undefined,
  fallback: string,
  names?: StaffLinkCourseNames,
): string {
  const templateId = course?.courseTemplateId
  const templateName = nonblankName(course?.courseTemplateName) ??
    (templateId == null ? undefined : nonblankName(names?.templates?.[templateId]))
  if (templateName) {
    return templateId == null ? templateName : siteText?.(`template:${templateId}`, 'name', templateName) ?? templateName
  }

  const typeId = course?.courseTypeId
  const typeName = nonblankName(course?.courseTypeName) ??
    (typeId == null ? undefined : nonblankName(names?.types?.[typeId]))
  if (typeName) {
    return typeId == null ? typeName : siteText?.(`type:${typeId}`, 'name', typeName) ?? typeName
  }

  return fallback
}
