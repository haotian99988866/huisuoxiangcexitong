export function groupKtvPriceLines(lines) {
  const intro = []
  const groups = [
    { title: '套餐优惠', lines: [] },
    { title: '包房消费', lines: [] },
    { title: '预订须知', lines: [] },
    { title: '其他说明', lines: [] },
  ]

  for (const line of lines) {
    if (/^名玺(?:水汇)?\s*ktv.*消费(?:明细|说明)\s*$/i.test(line)) {
      intro.push(line)
    } else if (/不存|提前告知|请及时|须知|提成|注意|温馨提示/.test(line)) {
      groups[2].lines.push(line)
    } else if (/(?:大房|小房|泡[池澡]房|包房).*(?:定食|最低消费|低消|房费)|(?:定食|最低消费).*(?:大房|小房|泡[池澡]房|包房)/.test(line)) {
      groups[1].lines.push(line)
    } else if (/酒水套餐|买[一二两\d]+送[一二两\d]+|酒水.*(?:活动|优惠)/.test(line)) {
      groups[0].lines.push(line)
    } else {
      groups[3].lines.push(line)
    }
  }
  return { intro, groups: groups.filter(group => group.lines.length > 0) }
}
