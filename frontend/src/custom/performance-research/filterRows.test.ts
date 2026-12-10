import { describe, expect, it } from 'vitest'

import { matchesName } from './filterRows'

describe('matchesName', () => {
  it('空关键字不过滤，只输入空格也算空', () => {
    expect(matchesName('两连板', '2687', '')).toBe(true)
    expect(matchesName('两连板', '2687', '   ')).toBe(true)
  })

  it('中文名子串匹配，忽略大小写', () => {
    expect(matchesName('两连板放量突破', '2687', '放量')).toBe(true)
    expect(matchesName('Breakout Retest', 'csg_a', 'breakout')).toBe(true)
    expect(matchesName('两连板放量突破', '2687', '缩量')).toBe(false)
  })

  it('也匹配对象编号，方便从任务池或报告里复制过来搜', () => {
    expect(matchesName('两连板放量突破', '2687', '2687')).toBe(true)
    expect(matchesName('两连板放量突破', '2687', '26')).toBe(true)
  })

  it('关键字首尾空格不影响匹配', () => {
    expect(matchesName('两连板放量突破', '2687', ' 放量 ')).toBe(true)
  })
})
