import os
from dotenv import load_dotenv
load_dotenv()

import boto3
from botocore.config import Config

AWS_KEY    = os.environ.get('AWS_ACCESS_KEY_ID')
AWS_SECRET = os.environ.get('AWS_SECRET_ACCESS_KEY')
AWS_REGION = os.environ.get('AWS_DEFAULT_REGION', 'us-west-2')

print('=== IAM Identity Check ===')
try:
    sts = boto3.client(
        'sts',
        region_name=AWS_REGION,
        aws_access_key_id=AWS_KEY,
        aws_secret_access_key=AWS_SECRET,
    )
    identity = sts.get_caller_identity()
    print(f'Account: {identity["Account"]}')
    print(f'User ARN: {identity["Arn"]}')
    print(f'UserId: {identity["UserId"]}')
    print()
except Exception as e:
    print(f'STS check failed: {e}')
    print()

s3 = boto3.client(
    's3',
    region_name=AWS_REGION,
    aws_access_key_id=AWS_KEY,
    aws_secret_access_key=AWS_SECRET,
    config=Config(retries={'max_attempts': 1, 'mode': 'standard'})
)

BUCKET = 'usgs-landsat'
TEST_KEY = 'collection02/level-2/standard/oli-tirs/2021/176/039/LC08_L2SP_176039_20211129_20211208_02_T1/LC08_L2SP_176039_20211129_20211208_02_T1_SR_B4.TIF'

print('=== Test 1: HEAD without RequestPayer ===')
try:
    resp = s3.head_object(Bucket=BUCKET, Key=TEST_KEY)
    print(f'SUCCESS (no RequestPayer needed): {resp["ContentLength"] / 1e6:.1f} MB')
except Exception as e:
    print(f'FAILED: {e}')

print()
print('=== Test 2: HEAD with RequestPayer=requester ===')
try:
    resp = s3.head_object(Bucket=BUCKET, Key=TEST_KEY, RequestPayer='requester')
    size_mb = resp['ContentLength'] / 1e6
    print(f'SUCCESS! Size={size_mb:.1f} MB')
except Exception as e:
    print(f'FAILED: {e}')

print()
print('=== Test 3: List objects in bucket (no RequestPayer) ===')
try:
    resp = s3.list_objects_v2(
        Bucket=BUCKET,
        Prefix='collection02/level-2/standard/oli-tirs/2021/176/039/',
        MaxKeys=5
    )
    for obj in resp.get('Contents', []):
        print(f'  Found: {obj["Key"].split("/")[-1]} ({obj["Size"]/1e6:.1f} MB)')
    if not resp.get('Contents'):
        print('  No objects listed (might need RequestPayer)')
except Exception as e:
    print(f'FAILED: {e}')

print()
print('=== Test 4: List with RequestPayer ===')
try:
    resp = s3.list_objects_v2(
        Bucket=BUCKET,
        Prefix='collection02/level-2/standard/oli-tirs/2021/176/039/',
        MaxKeys=5,
        RequestPayer='requester'
    )
    for obj in resp.get('Contents', []):
        print(f'  Found: {obj["Key"].split("/")[-1]} ({obj["Size"]/1e6:.1f} MB)')
    if not resp.get('Contents'):
        print('  No objects returned')
except Exception as e:
    print(f'FAILED: {e}')
