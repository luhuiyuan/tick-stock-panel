/** 名称筛选框的匹配规则：忽略大小写与首尾空格，空关键字表示不过滤。
 *
 * 除了中文名，也匹配对象 id —— 用户经常从任务池或报告里复制编号过来搜。
 */
export function matchesName(name: string, id: string, query: string): boolean {
  const keyword = query.trim().toLowerCase()
  if (!keyword) return true
  return name.toLowerCase().includes(keyword) || id.toLowerCase().includes(keyword)
}
