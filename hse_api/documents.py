"""Convert only the visible technical/educational parts of SmartLMS pages to JSON."""
from datetime import datetime
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

from .common import MOSCOW, NotAvailable, SourceError, normalize
from .links import LMS, activity_id, checked_url, file_url, material_url, module_url, positive


def clean(scope):
    for node in scope.select('script,style,noscript,template,form,input,button,.accesshide,.sr-only,'
                             '.visually-hidden,.action-menu,.dropdown-menu,[hidden]'):
        node.decompose()
    return scope


def text(node):
    return normalize(node.get_text(' ', strip=True)) if node else ''


def plain(html):
    return text(clean(BeautifulSoup(html or '', 'html.parser')))


def main(html):
    page = BeautifulSoup(html, 'html.parser')
    scope = page.select_one('#region-main') or page.select_one('[role=main]')
    if scope is None:
        raise SourceError('Не найдена область данных SmartLMS')
    if scope.select_one('.errorbox, .errormessage, [data-errorcode], .alert-danger[data-rel=error]'):
        raise NotAvailable()
    return clean(scope)


def fields(scope):
    result = []
    for row in scope.select('tr, dl'):
        if row.name == 'dl':
            pairs = [(key, key.find_next_sibling('dd')) for key in row.select('dt')]
        else:
            cells = row.find_all(['td', 'th'], recursive=False)
            pairs = [cells] if len(cells) == 2 and cells[1].name == 'td' else []
        for key, value in pairs:
            if text(key) and value:
                result.append({'label': text(key).rstrip(':'), 'value': text(value)})
    return result


def profile(html):
    scope = main(html)
    tree = scope.select_one('.userprofile, .profile_tree')
    if not tree:
        raise SourceError('Неизвестный формат профиля')
    header = BeautifulSoup(html, 'html.parser').select_one('#page-header h1')
    return {'name': text(header) or None, 'fields': fields(tree)}


def notifications(data):
    results = []
    for row in data['notifications']:
        if row.get('deleted') or not positive(row['id']):
            continue
        message = row.get('fullmessagehtml') or row.get('fullmessage') or row.get('text') or row.get('smallmessage')
        results.append(dict(id=int(row['id']), title=plain(row['subject']), text=plain(message),
                            read=bool(row['read']), kind=normalize(row.get('eventtype')),
                            url=material_url(row.get('contexturl')),
                            time=datetime.fromtimestamp(int(row['timecreated']), MOSCOW).isoformat(timespec='seconds')))
    return {'notifications': results, 'unread': int(data['unreadcount'])}


def overview(html):
    scope = main(html)
    table = scope.select_one('#overview-grade, .generaltable, table.flexible')
    if not table:
        raise NotAvailable()
    grades = []
    for tr in table.select('tr'):
        cells = tr.find_all(['th', 'td'], recursive=False)
        if len(cells) < 2 or cells[1].name != 'td' or not text(cells[0]):
            continue
        anchor = cells[0].select_one('a[href]')
        cid = None
        if anchor:
            try:
                url = checked_url(urljoin(LMS, anchor['href']))
                if url.path in ('/course/user.php', '/course/view.php', '/grade/report/user/index.php'):
                    cid = positive(url.params.get('id'))
            except (SourceError, ValueError):
                pass
        grades.append(dict(course_id=cid, title=text(cells[0]), grade=text(cells[1]) or None))
    return {'grades': grades}


def report(html):
    scope = main(html)
    table = scope.select_one('table.user-grade')
    if not table:
        raise NotAvailable()
    items = []
    for row in table.select('tr'):
        title = row.select_one('.column-itemname:not(.header)')
        if not title or 'spacer' in row.get('class', []):
            continue
        name = title.select_one('.rowtitle') or title
        link = name.select_one('a[href]') or title.select_one('a[href*="/mod/"]')
        url = module_url(link['href']) if link else None
        kind = next((k for k in ('courseitem', 'categoryitem', 'category') if k in title.get('class', [])
                     or title.select_one('.' + k)), 'item')
        values = {klass[7:]: text(cell) or None for cell in row.select('td[class*="column-"]')
                  for klass in cell.get('class', []) if klass.startswith('column-')}
        items.append(dict(title=text(name), kind=kind, activity_id=activity_id(url),
                          grade=values.get('grade'), weight=values.get('weight'), range=values.get('range'),
                          percentage=values.get('percentage'), feedback=values.get('feedback'),
                          contribution=values.get('contributiontocoursetotal'), columns=values))
    if not items and table.select_one('tbody td'):
        raise SourceError('Неизвестный формат журнала')
    return {'items': items}


def attachments(scope, base, register):
    files, links = {}, {}
    for node in scope.select('a[href], img[src], video[src], audio[src], source[src], object[data], iframe[src]'):
        raw = node.get('href') or node.get('src') or node.get('data')
        if not raw:
            continue
        url = file_url(raw, base)
        if url and url not in files:
            files[url] = register(url)
        elif not url and node.name in ('a', 'iframe') and (url := material_url(raw, base)):
            links[url] = dict(title=text(node) or node.get('title', ''), url=url)
        if len(files) + len(links) > 2000:
            raise SourceError('Слишком много вложений')
    return dict(files=list(files.values()), links=list(links.values()))


def sections(html, base, register):
    content = main(html).select_one('.course-content')
    if not content:
        raise SourceError('Неизвестная структура курса')
    result = []
    for section in content.select('.course-section, li.section, div.section, section.section') or [content]:
        heading = section.select_one('.sectionname, .section-title, [data-for=section_title]')
        summary = section.select_one('.summary, .section-summary, [data-for=sectioninfo]')
        entries = []
        for item in section.select('.activity'):
            parent = item.find_parent(class_='course-section')
            if parent and parent is not section:
                continue
            anchor = item.select_one('.activityname a[href], a.aalink[href]')
            url = module_url(anchor['href']) if anchor else None
            kind = next((c[8:] for c in item.get('class', []) if c.startswith('modtype_')), None)
            label = item.select_one('.activityname, .instancename')
            description = item.select_one('.activity-altcontent, .activity-description, .contentafterlink')
            entries.append(dict(id=activity_id(url), kind=kind, title=text(label),
                                description=text(description) or (text(item) if kind == 'label' else ''),
                                availability=text(item.select_one('.availabilityinfo, .availability-info')),
                                dates=text(item.select_one('.activity-dates')),
                                completion=text(item.select_one('.completion-info, [data-region=completion-info]'))))
        result.append(dict(id=positive(section.get('data-id') or section.get('data-sectionid')),
                           title=text(heading) or section.get('data-sectionname', ''),
                           summary=text(summary), entries=entries))
    return {'sections': result, **attachments(content, base, register)}


def assignment(scope):
    submission = scope.select_one('.submissionstatustable, .submissionsummarytable')
    feedback = scope.select_one('.feedback, .feedbacktable')
    status = fields(submission) if submission else []
    review = fields(feedback) if feedback else []

    def lookup(rows, *keys):
        return next((v['value'] for v in rows if v['label'].casefold() in keys), None)

    return dict(submission_status=lookup(status, 'submission status', 'состояние ответа',
                                         'статус ответа', 'состояние отправки'),
                grading_status=lookup(status, 'grading status', 'состояние оценивания', 'статус оценивания'),
                last_modified=lookup(status, 'last modified', 'последнее изменение', 'ответ изменен',
                                     'последнее изменение ответа', 'последнее редактирование'),
                grade=lookup(review, 'grade', 'оценка'), submission=status, feedback=review)


def quiz(scope):
    info = scope.select_one('.quizinfo')
    attempts = []
    for table in scope.select('table.quizattemptsummary, .quizattemptsummary table, table.quizattempts'):
        labels = [text(th) for th in table.select('thead tr:first-child th')]
        for tr in table.select('tbody tr') or table.select('tr'):
            cells = tr.find_all(['td', 'th'], recursive=False)
            if not tr.find('td'):
                if not labels:
                    labels = [text(t) for t in cells]
                continue
            attempts.append(dict(title=text(cells[0]), fields=[
                dict(label=labels[i] if i < len(labels) else '', value=text(cell))
                for i, cell in enumerate(cells)]))
    if not attempts:
        for card in scope.select('.quizattemptsummary .card, .quizattemptsummary .attempt, '
                                 '.quizattemptsummary.card, [data-quiz-attempt-id], .quizattemptsummaryitem'):
            attempts.append(dict(title=text(card.select_one('h3,h4,.card-header')), fields=fields(card)
                                 or [dict(label='', value=text(card))]))
    summary = scope.select_one('.quizattemptsummary, .quizattempts')
    return dict(settings=[text(p) for p in info.select('p') if text(p)] if info else [],
                result=text(scope.select_one('.quizgradefeedback, .quizgrade, #feedback')) or None,
                attempts=attempts, summary=text(summary))


def forum(scope, base):
    discussions = {}
    for link in scope.select('a[href*="discuss.php"]'):
        try:
            url = checked_url(urljoin(base, link['href']))
        except (ValueError, httpx.InvalidURL):
            continue
        key = positive(url.params.get('d'))
        if not key or url.path != '/mod/forum/discuss.php' or key in discussions or not text(link):
            continue
        row = link.find_parent('tr') or link.parent
        discussions[key] = dict(id=key, title=text(link), author=text(row.select_one('.author')),
                                replies=text(row.select_one('.replies')), last_post=text(row.select_one('.lastpost')))
    return list(discussions.values())


def discussion(html, base, register):
    scope = main(html)
    posts = []
    for node in scope.select('article[data-post-id], article.forum-post, .forumpost'):
        if node.find_parent('article', attrs={'data-post-id': True}):
            continue
        body = node.select_one('.post-content-container, .posting, [data-region=post-content]')
        if body is None:
            continue
        when = node.select_one('time')
        posts.append(dict(id=positive(node.get('data-post-id') or node.get('id', '').lstrip('p')),
                          title=text(node.select_one('.subject, [data-region=post-subject], h3')),
                          author=text(node.select_one('.author a, [data-region=author]')),
                          time=when.get('datetime') if when else None, text=text(body),
                          **attachments(node, base, register)))
    if not posts:
        raise NotAvailable()
    return {'posts': posts}


def activity(html, item, register):
    scope = main(html)
    kind, base = item['kind'], item['url']
    intro = scope.select_one('#intro, .activity-description, .activity-header .generalbox')
    body = scope.select_one('#page-content .generalbox, [role=main] > .generalbox, .book_content, '
                            '.resourcecontent, .urlworkaround, .resourceworkaround, .foldertree')
    dates = scope.select_one('.activity-dates, [data-region=activity-dates]')
    result = dict(description=text(intro) or item['text'], dates=text(dates) or item['dates'],
                  completion=text(scope.select_one('.completion-info')), content=text(body),
                  **attachments(scope, base, register))
    if kind == 'assign':
        result['assignment'] = assignment(scope)
    elif kind == 'quiz':
        result['quiz'] = quiz(scope)
    elif kind == 'forum':
        result['discussions'] = forum(scope, base)
        if not result['discussions'] and not scope.select_one('.forumnodiscuss, .discussion-list, .forum-post'):
            raise NotAvailable()
    elif kind == 'page' and not body:
        raise SourceError('Не найдена страница материала')
    return result


def calendar(data):
    events = {}
    for week in data['weeks']:
        for day in week['days']:
            for event in day['events']:
                if not event.get('visible', True):
                    continue
                key = positive(event['id'])
                when = event['timestart']
                if not key or type(when) is not int or not 0 < when < 4_102_444_800:
                    raise SourceError('Неверные данные календаря')
                course = event.get('course') or {}
                kind = normalize(event.get('eventtype'))
                url = module_url(event.get('url')) or module_url(event.get('viewurl'))
                events[key] = dict(id=key, title=plain(event['name']), time=datetime.fromtimestamp(
                    when, MOSCOW).isoformat(timespec='seconds'), duration=event.get('timeduration'),
                    course_id=positive(course.get('id')), subject=plain(course.get('fullname')),
                    description=plain(event.get('description')), location=plain(event.get('location')),
                    kind=kind, due=kind in ('due', 'close', 'submissionend', 'assessmentend'),
                    url=url or f'{LMS}/calendar/view.php?view=day&time={when}')
    return {'events': sorted(events.values(), key=lambda event: (event['time'], event['id']))}
