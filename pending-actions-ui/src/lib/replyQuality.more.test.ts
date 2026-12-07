import { describe, expect, it } from 'vitest'
import { checkMessage, type QualityContext, type QualityIssue } from './replyQuality'

const SIG = 'Best, Shawn\nshawn.becker@spexture.com'
const body = (middle: string, greeting = 'Hi Sam,') => `${greeting}\n\n${middle}\n\n${SIG}`

function check(text: string, over: Partial<QualityContext> = {}): QualityIssue[] {
  return checkMessage(text, { firstName: 'Sam', theirMessage: '', kind: 'reply', ...over })
}
const ids = (text: string, over: Partial<QualityContext> = {}) => check(text, over).map((i) => i.id)
const issue = (text: string, id: string, over: Partial<QualityContext> = {}) => {
  const found = check(text, over).find((i) => i.id === id)
  if (!found) throw new Error(`no "${id}" issue`)
  return found
}

describe('checkMessage house rules', () => {
  it('has nothing to say about an empty message', () => {
    expect(check('  \n ')).toEqual([])
  })

  it('flags an availability or start-date statement as a house rule', () => {
    const found = issue(body('I am available to start in two weeks.'), 'availability')
    expect(found.level).toBe('rule')
    expect(found.message).toBe('Includes an availability or start-date statement.')
    expect(found.fix).toBeUndefined()
    expect(ids(body('My notice period is short.'))).toContain('availability')
    expect(ids(body('Happy to talk whenever suits you.'))).toEqual([])
  })

  it('flags each banned term with what to write instead', () => {
    const banned = (middle: string) =>
      check(body(middle))
        .filter((i) => i.id.startsWith('banned:'))
        .map((i) => i.suggestion)
    expect(banned('I work through Spexture LLC.')).toEqual([
      'Use "Spexture" or "Spexture (Independent Consulting)" — never "Spexture LLC".',
    ])
    expect(banned('It had sub-100ms lookups.')).toEqual(['Remove "sub-100ms".'])
    expect(banned('I built it with Cline.')).toEqual(['Remove "Cline".'])
    expect(banned('I worked on Member Nav.')).toEqual(['Remove "Member Nav".'])
    expect(banned('I interviewed at Cambria.')).toEqual(['The name is "Cambia Health Solutions".'])
    expect(check(body('I work through Spexture LLC.')).find((i) => i.id.startsWith('banned:'))?.level).toBe('rule')
    // "decline" contains the letters of a banned name but is not it.
    expect(banned('I have to decline this one.')).toEqual([])
  })
})

describe('checkMessage greeting', () => {
  it('asks for a greeting line and can add it when the name is known', () => {
    const text = `Thanks for the note.\n\n${SIG}`
    const found = issue(text, 'greeting')
    expect(found.level).toBe('suggest')
    expect(found.message).toBe('No greeting line.')
    expect(found.suggestion).toBe('Start with "Hi Sam,".')
    const fixed = found.fix!(`\n  ${text}`)
    expect(fixed).toBe(`Hi Sam,\n\n${text}`)
    expect(check(fixed)).toEqual([])
  })

  it('uses the formal line for a doctor', () => {
    const found = issue(`Thanks for the note.\n\n${SIG}`, 'greeting', { firstName: 'Dr. Lee' })
    expect(found.suggestion).toBe('Start with "Hello, Dr. Lee.".')
    expect(found.fix!('Thanks.')).toBe('Hello, Dr. Lee.\n\nThanks.')
  })

  it('asks for a greeting without offering a fix when it has no name to use', () => {
    const found = issue(`Thanks for the note.\n\n${SIG}`, 'greeting', { firstName: '' })
    expect(found.suggestion).toBe('Start with "Hi <first name>,".')
    expect(found.fix).toBeUndefined()
  })

  it('says the greeting has no name, and fills the name in', () => {
    const text = body('Thanks for the note.', 'Hi,')
    const found = issue(text, 'greeting-name')
    expect(found.message).toBe('The greeting has no name.')
    expect(found.suggestion).toBe('Use "Hi Sam,".')
    expect(found.fix!(text)).toBe(body('Thanks for the note.'))
  })

  it('accepts any greeting when it does not know who the message is for', () => {
    expect(ids(body('Thanks for the note.', 'Hello Pat,'), { firstName: '' })).toEqual([])
  })
})

describe('checkMessage leftovers and length', () => {
  it('flags a placeholder left in the text', () => {
    for (const middle of ['I saw the [company] role.', 'I saw the <role title> role.', 'The start is TBD.', 'Call XXX.']) {
      const found = issue(body(middle), 'placeholder')
      expect(found.message).toBe('Looks like it still has a placeholder (<…>, […], TBD or XXX).')
      expect(found.fix).toBeUndefined()
    }
  })

  it('flags a message over 1200 characters, with its length', () => {
    const long = body('word '.repeat(260).trim())
    expect(long.length).toBeGreaterThan(1200)
    expect(issue(long, 'length').message).toBe(`Long for a recruiter reply (${long.length} characters).`)
    expect(ids(body('word '.repeat(200).trim()))).toEqual([])
  })
})

describe('checkMessage against their message', () => {
  it('flags re-asking W2 vs 1099 and the rate when they gave both', () => {
    const text = body("- Is this W2 or 1099?\n- What's the rate range for the role?")
    const found = ids(text, { theirMessage: 'This one is W2 only, paying $70 an hour.' })
    expect(found).toEqual(['reask:engagement', 'reask:rate'])
    expect(ids(text, { theirMessage: 'The team is in Denver.' })).toEqual([])
  })

  it('drops the job-description ask when their message already holds one', () => {
    const theirs = `Requirements: Python and SQL.\nResponsibilities: build pipelines.\n${'x'.repeat(900)}`
    const text = body('Could you paste the job description into the thread?\nI am interested in the role.')
    const fixed = issue(text, 'reask:jd', { theirMessage: theirs }).fix!(text)
    expect(fixed).toBe(body('I am interested in the role.'))
    // A short message that only mentions requirements is not taken for a full description.
    expect(ids(text, { theirMessage: 'Requirements are attached.' })).toEqual([])
  })

  it('takes the answered question out of a sentence when it does not sit on its own line', () => {
    const text = body('Thanks for the note. Is the role fully remote? I can talk this week.')
    const fixed = issue(text, 'reask:remote', { theirMessage: 'It is fully remote.' }).fix!(text)
    expect(fixed).toBe(body('Thanks for the note. I can talk this week.'))
  })

  it('flags a rate question the reply does not answer, and accepts an answer without a figure', () => {
    const theirs = 'What is your expected rate for this role?'
    const found = issue(body('Thanks for the details.'), 'answer:rate', { theirMessage: theirs })
    expect(found.message).toBe("They asked about your rate, and the reply doesn't answer.")
    expect(found.fix).toBeUndefined()
    expect(ids(body('The range you mentioned works for me.'), { theirMessage: theirs })).toEqual([])
  })

  it('flags a résumé request the reply does not mention, and accepts one that does', () => {
    const theirs = 'Please send me your resume so I can submit you.'
    const found = issue(body('Thanks for the details.'), 'answer:resume', { theirMessage: theirs })
    expect(found.message).toBe("They asked for your résumé, and the reply doesn't mention it.")
    expect(ids(body('My resume is attached.'), { theirMessage: theirs })).toEqual([])
    expect(ids(body('Thanks for the details.'), { theirMessage: 'Is your CV up to date?' })).toEqual(['answer:resume'])
  })

  it('reads the accented spelling of résumé, in their message and in the reply', () => {
    const plain = body('Thanks for the details.')
    for (const theirs of [
      'Please send your résumé.',
      'Could you send me your résumé?',
      'Is your résumé current?',
      'Please send over your Résumé, thanks.',
      'Please send your resumé',
      'Please send your re\u0301sume\u0301.', // e + combining accent, as some keyboards type it
    ]) {
      expect(ids(plain, { theirMessage: theirs })).toEqual(['answer:resume'])
      expect(ids(body("I've attached my résumé."), { theirMessage: theirs })).toEqual([])
      expect(ids(body('My résumé, as requested, is attached.'), { theirMessage: theirs })).toEqual([])
    }
    // Still whole words only.
    expect(ids(plain, { theirMessage: 'Shall we resumed the thread? Is the cvs export done?' })).toEqual([])
    expect(ids(plain, { theirMessage: 'Please send your resume.' })).toEqual(['answer:resume'])
    expect(ids(body('I will presume nothing.'), { theirMessage: 'Please send your resume.' })).toEqual(['answer:resume'])
  })

  it('reads their message only for a reply, not for a follow-up or a decline', () => {
    const theirs = 'What is your expected rate? Please send me your resume. Do you have time to talk tomorrow?'
    const text = body('Thanks for the details.')
    expect(ids(text, { theirMessage: theirs })).toEqual(['answer:rate', 'answer:call', 'answer:resume'])
    expect(ids(text, { theirMessage: theirs, kind: 'follow-up' })).toEqual([])
    expect(ids(text, { theirMessage: theirs, kind: 'decline' })).toEqual([])
  })
})
