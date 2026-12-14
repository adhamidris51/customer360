"""Worker-side bank contract; no API/Pydantic imports in the slim worker."""
import asyncio


BANK_GUIDANCE = ""

def bank_schema():
    return {'additionalProperties': False,
 'properties': {'topic': {'enum': ['tasks', 'follow_up', 'reports', 'other'],
                          'title': 'Topic',
                          'type': 'string'},
                'title': {'maxLength': 160, 'minLength': 1, 'title': 'Title', 'type': 'string'},
                'cases': {'items': {'additionalProperties': False,
                                    'properties': {'key': {'pattern': '^[a-zA-Z0-9_-]{1,80}$',
                                                           'title': 'Key',
                                                           'type': 'string'},
                                                   'record_ids': {'items': {'type': 'string'},
                                                                  'minItems': 1,
                                                                  'title': 'Record Ids',
                                                                  'type': 'array'},
                                                   'document': {'additionalProperties': False,
                                                                'properties': {'language': {'default': 'en',
                                                                                            'enum': ['en',
                                                                                                     'ar'],
                                                                                            'title': 'Language',
                                                                                            'type': 'string'},
                                                                               'direction': {'default': 'ltr',
                                                                                             'enum': ['ltr',
                                                                                                      'rtl'],
                                                                                             'title': 'Direction',
                                                                                             'type': 'string'},
                                                                               'heading': {'additionalProperties': False,
                                                                                           'properties': {'label': {'default': '',
                                                                                                                    'maxLength': 200,
                                                                                                                    'title': 'Label',
                                                                                                                    'type': 'string'},
                                                                                                          'title': {'maxLength': 300,
                                                                                                                    'minLength': 1,
                                                                                                                    'title': 'Title',
                                                                                                                    'type': 'string'},
                                                                                                          'identifier': {'default': '',
                                                                                                                         'maxLength': 100,
                                                                                                                         'title': 'Identifier',
                                                                                                                         'type': 'string'},
                                                                                                          'badge': {'default': '',
                                                                                                                    'maxLength': 100,
                                                                                                                    'title': 'Badge',
                                                                                                                    'type': 'string'},
                                                                                                          'subtitle': {'default': '',
                                                                                                                       'maxLength': 500,
                                                                                                                       'title': 'Subtitle',
                                                                                                                       'type': 'string'}},
                                                                                           'required': ['title'],
                                                                                           'title': 'DetailHeading',
                                                                                           'type': 'object'},
                                                                               'components': {'items': {'oneOf': [{'additionalProperties': False,
                                                                                                                   'properties': {'type': {'const': 'facts',
                                                                                                                                           'title': 'Type',
                                                                                                                                           'type': 'string'},
                                                                                                                                  'title': {'default': '',
                                                                                                                                            'maxLength': 200,
                                                                                                                                            'title': 'Title',
                                                                                                                                            'type': 'string'},
                                                                                                                                  'items': {'items': {'additionalProperties': False,
                                                                                                                                                      'properties': {'label': {'maxLength': 200,
                                                                                                                                                                               'minLength': 1,
                                                                                                                                                                               'title': 'Label',
                                                                                                                                                                               'type': 'string'},
                                                                                                                                                                     'value': {'maxLength': 4000,
                                                                                                                                                                               'title': 'Value',
                                                                                                                                                                               'type': 'string'},
                                                                                                                                                                     'wide': {'default': False,
                                                                                                                                                                              'title': 'Wide',
                                                                                                                                                                              'type': 'boolean'}},
                                                                                                                                                      'required': ['label',
                                                                                                                                                                   'value'],
                                                                                                                                                      'title': 'DetailFact',
                                                                                                                                                      'type': 'object'},
                                                                                                                                            'maxItems': 100,
                                                                                                                                            'minItems': 1,
                                                                                                                                            'title': 'Items',
                                                                                                                                            'type': 'array'}},
                                                                                                                   'required': ['type',
                                                                                                                                'items'],
                                                                                                                   'title': 'DetailFacts',
                                                                                                                   'type': 'object'},
                                                                                                                  {'additionalProperties': False,
                                                                                                                   'properties': {'type': {'const': 'markdown',
                                                                                                                                           'title': 'Type',
                                                                                                                                           'type': 'string'},
                                                                                                                                  'title': {'default': '',
                                                                                                                                            'maxLength': 200,
                                                                                                                                            'title': 'Title',
                                                                                                                                            'type': 'string'},
                                                                                                                                  'text': {'maxLength': 60000,
                                                                                                                                           'minLength': 1,
                                                                                                                                           'title': 'Text',
                                                                                                                                           'type': 'string'},
                                                                                                                                  'collapsible': {'default': False,
                                                                                                                                                  'title': 'Collapsible',
                                                                                                                                                  'type': 'boolean'},
                                                                                                                                  'expanded': {'default': True,
                                                                                                                                               'title': 'Expanded',
                                                                                                                                               'type': 'boolean'}},
                                                                                                                   'required': ['type',
                                                                                                                                'text'],
                                                                                                                   'title': 'DetailMarkdown',
                                                                                                                   'type': 'object'},
                                                                                                                  {'additionalProperties': False,
                                                                                                                   'properties': {'type': {'const': 'steps',
                                                                                                                                           'title': 'Type',
                                                                                                                                           'type': 'string'},
                                                                                                                                  'title': {'default': '',
                                                                                                                                            'maxLength': 200,
                                                                                                                                            'title': 'Title',
                                                                                                                                            'type': 'string'},
                                                                                                                                  'items': {'items': {'additionalProperties': False,
                                                                                                                                                      'properties': {'label': {'default': '',
                                                                                                                                                                               'maxLength': 200,
                                                                                                                                                                               'title': 'Label',
                                                                                                                                                                               'type': 'string'},
                                                                                                                                                                     'text': {'maxLength': 10000,
                                                                                                                                                                              'minLength': 1,
                                                                                                                                                                              'title': 'Text',
                                                                                                                                                                              'type': 'string'}},
                                                                                                                                                      'required': ['text'],
                                                                                                                                                      'title': 'DetailStep',
                                                                                                                                                      'type': 'object'},
                                                                                                                                            'maxItems': 100,
                                                                                                                                            'minItems': 1,
                                                                                                                                            'title': 'Items',
                                                                                                                                            'type': 'array'}},
                                                                                                                   'required': ['type',
                                                                                                                                'items'],
                                                                                                                   'title': 'DetailSteps',
                                                                                                                   'type': 'object'}]},
                                                                                              'maxItems': 100,
                                                                                              'minItems': 1,
                                                                                              'title': 'Components',
                                                                                              'type': 'array'}},
                                                                'required': ['heading', 'components'],
                                                                'title': 'DetailDocument',
                                                                'type': 'object'}},
                                    'required': ['key', 'record_ids', 'document'],
                                    'title': 'BankCase',
                                    'type': 'object'},
                          'maxItems': 100,
                          'minItems': 1,
                          'title': 'Cases',
                          'type': 'array'},
                'business_date': {'format': 'date', 'title': 'Business Date', 'type': 'string'},
                'preview': {'default': False, 'title': 'Preview', 'type': 'boolean'}},
 'required': ['topic', 'title', 'cases', 'business_date'],
 'title': 'PersonalBank',
 'type': 'object',
 'description': 'Explicit personal daily Bank content; employee management summaries use team_bank.'}


def team_bank_schema():
    return {'type': 'object', 'additionalProperties': False, 'properties': {
        'business_date': {'type': 'string', 'format': 'date'},
        'title': {'type': 'string', 'minLength': 1, 'maxLength': 160},
        'preview': {'type': 'boolean', 'default': False},
        'report_type': {'type': 'string', 'enum': ['tasks','follow_up','reports','qa','other'], 'default': 'other'}}, 'required': ['business_date', 'title']}


async def publish_bank_files(worker, prefix, lease, data, destination, root, report_files):
    """Publish and verify existing scoped artifacts, then attach before the native send."""
    import hashlib
    from .drive_delivery import selected_drive
    from .dingtalk_files import FileTransferError, MAX_FILE_BYTES
    from .workspace_files import read_workspace_file
    drive = selected_drive(worker.files)
    if drive is None:
        raise FileTransferError('Bank file links require configured recipient-scoped Drive publication.')
    report = data['report']
    links = []
    for index, file in enumerate(report_files):
        name, content = read_workspace_file(root, file['path'], max_bytes=MAX_FILE_BYTES)
        if hashlib.sha256(content).hexdigest() != file['sha256']:
            raise ValueError('Bank report file changed after verification.')
        stored = await asyncio.to_thread(drive.publish, destination, filename=name.name, content=content,
            delivery_key=prefix + str(index), source={'kind': 'report', 'delivery_prefix': prefix,
                'workspace': str(root), 'path': file['path'], 'run_id': report.get('run_id'),
                'delivery_batch_id': report.get('delivery_batch_id')})
        links.append({'path': file['path'], 'sha256': file['sha256'], 'name': name.name, 'url': stored['url']})
    return await worker.api(prefix + 'bank-files', {**lease, 'files': links})


async def deliver_bank(cards, api, prefix, lease, staff_id):
    """One serialized native create/update. Ambiguous sends stay reserved."""
    from .ai_card import AiCardError, CardNotSentError, CardRateLimitError
    while True:
        claim = await api(prefix + 'bank-delivery', lease)
        if claim['status'] == 'accepted':
            return
        if claim['status'] != 'busy':
            break
        # The existing worker heartbeat retains this job while another short
        # bank write completes. An uncertain predecessor returns an explicit error.
        await asyncio.sleep(2)
    if claim['status'] != 'claimed':
        raise AiCardError('Bank delivery was not claimed.')
    try:
        if claim['operation'] == 'create':
            payload = {'cardTemplateId': claim['template_id'], 'outTrackId': claim['out_track_id'],
                       'cardData': {'cardParamMap': claim['params']}, 'callbackType': 'STREAM',
                       'imRobotOpenSpaceModel': {'supportForward': False}, 'userIdType': 1,
                       'openSpaceId': 'dtv1.card//IM_ROBOT.' + staff_id,
                       'imRobotOpenDeliverModel': {'spaceType': 'IM_ROBOT',
                           'robotCode': str(cards.dingtalk_client.credential.client_id),
                           'extension': {'dynamicSummary': 'true'}}}
            response = await cards._call('POST', '/v1.0/card/instances/createAndDeliver', payload, check_result=True)
            results = (response.get('result') or {}).get('deliverResults', [])
            if response.get('success') is not True or len(results) != 1 or results[0].get('success') is not True or not results[0].get('carrierId'):
                raise AiCardError('Native bank delivery was not explicitly accepted.')
        else:
            response = await cards._call('PUT', '/v1.0/card/instances', {
                'outTrackId': claim['out_track_id'], 'cardData': {'cardParamMap': claim['params']},
                'cardUpdateOptions': {'updateCardDataByKey': False}})
            if response.get('success') is not True or response.get('result') is not True:
                raise AiCardError('Native bank update was not explicitly accepted.')
    except (CardNotSentError, CardRateLimitError):
        await api(prefix + 'bank-delivery?not_sent=true', lease)
        raise
    await api(prefix + 'bank-delivery?accepted=true', lease)
