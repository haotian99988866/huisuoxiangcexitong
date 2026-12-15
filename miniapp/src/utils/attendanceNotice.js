export function staffAttendanceNotice({
  photoFirst, attendanceOnly, visibleCount, searchTerm, boardFilter,
  rosterAvailable, hasDutyCodes, shiftName,
}) {
  if (!photoFirst || !attendanceOnly || visibleCount || searchTerm || boardFilter !== '全部') return null

  return {
    title: !rosterAvailable && !hasDutyCodes
      ? `${shiftName}出勤尚未同步`
      : `${shiftName}暂无可展示出勤档案`,
  }
}

export function deliveryAttendanceNotice({ photoFirst, attendanceOnly, visibleCount, shift }) {
  if (!photoFirst || !attendanceOnly || visibleCount) return null
  const currentShift = shift || '本班'
  return {
    title: `${currentShift}暂无可展示出勤档案`,
    description: `当前没有可展示的${currentShift}外送出勤档案。`,
  }
}
