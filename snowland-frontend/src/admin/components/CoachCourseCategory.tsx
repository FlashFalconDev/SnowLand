export default function CoachCourseCategory({ name }: { name?: string }) {
  if (!name) return null
  return <span className="shrink-0 rounded-full bg-violet-100 px-2 py-0.5 text-xs font-medium text-violet-800 dark:bg-violet-900/40 dark:text-violet-200">{name}</span>
}
