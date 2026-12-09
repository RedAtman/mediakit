import logging
import unittest
import uuid

from src.models import Media
from src.schemas import StateChoices
from utils import response

logger = logging.getLogger()


class MediaTest(unittest.TestCase):
    def setUp(self):
        # Use a unique md5 for each test to avoid UNIQUE constraint violations
        self.test_md5 = str(uuid.uuid4())
        self.model: Media = Media.get_or_create(md5=self.test_md5, title='test_video', dirname='/tmp/test')

    def tearDown(self):
        # Clean up the test record
        try:
            self.model.delete()
        except Exception:
            pass

    def test_get_or_create_updates_title_dirname_on_existing_md5(self):
        m1 = Media.get_or_create(md5=self.test_md5, title='original.mp4', dirname='/tmp/original')
        self.assertEqual(m1.title, 'original.mp4')
        self.assertEqual(m1.dirname, '/tmp/original')

        m2 = Media.get_or_create(md5=self.test_md5, title='moved.mp4', dirname='/tmp/moved')
        self.assertEqual(m2.title, 'moved.mp4')
        self.assertEqual(m2.dirname, '/tmp/moved')
        self.assertIsNotNone(m2.updated_at)
        # 新行不带任何 action 的 key (缺失 == unprocessed)
        self.assertEqual(m2.state, {})
        self.model = m2

    def test_update_state(self):
        result = self.model.update_state('compress', StateChoices.finished)
        logger.debug(result)
        assert isinstance(result, response.Result)

    def test_update_state_writes_only_the_touched_key(self):
        self.model.update_state('compress', StateChoices.finished)
        self.assertEqual(Media.get(md5=self.test_md5).state, {'compress': 2})

    def test_get_or_create_skips_title_dirname_update_when_finished(self):
        """Finished records must stay untouched: no title/dirname sync and no updated_at bump."""
        self.model.update_state('compress', StateChoices.finished)
        existing = Media.get(md5=self.test_md5)
        if existing is None:
            self.fail('test record should exist')
        before = existing.updated_at

        # Simulate re-scan with different title/dirname (e.g. a duplicate file with same md5)
        m = Media.get_or_create(md5=self.test_md5, title='moved.mp4', dirname='/tmp/moved')
        self.assertEqual(m.title, 'test_video')
        self.assertEqual(m.dirname, '/tmp/test')
        self.assertEqual(m.updated_at, before)


class UpdateStateSurvivesPoisonedObjectTest(unittest.TestCase):
    """update_state 不能依赖调用方对象的会话状态.

    实测事故 (2026-12-08): 一次 sqlite "unable to open database file" 触发
    get_session 的 rollback, rollback 把长期持有的 Media 对象属性 expire 掉;
    之后该任务每次写库都抛 DetachedInstanceError (4 小时共 161 次), 进度永远冻结,
    完成时也写不进终态 -> 行停在中间值, 而源文件已经被 soft_remove 走了.
    """

    def setUp(self):
        from src.models import Media

        self.md5 = str(uuid.uuid4())
        self.model = Media.get_or_create(md5=self.md5, title='poisoned', dirname='/tmp/x')

    def tearDown(self):
        # 不加这一步, 每跑一次测试就在用户真实的 db.db 里留下一条 /tmp/x 行
        try:
            # 新删行测试会先删掉它; 不先查一下, delete() 会喷 "expected to delete 1 row(s)"
            if Media.get(md5=self.md5) is not None:
                self.model.delete()
        except Exception:
            pass

    def test_update_state_works_on_a_detached_expired_object(self):
        from sqlalchemy.orm.exc import DetachedInstanceError

        from src.models import Media
        from src.models._session import session
        from src.models.media import Base

        with session(Base.metadata) as s:
            poisoned = s.query(Media).filter_by(md5=self.md5).first()
            s.expire_all()  # 模拟 rollback 的后果: 属性全部过期
        # 出会话后就是 detached + expired —— 真实事故里的那个对象
        with self.assertRaises(DetachedInstanceError):
            _ = poisoned.state

        poisoned.update_state('compress', 2)  # 应当自愈, 不依赖会话

        self.assertEqual(Media.get(md5=self.md5).state.get('compress'), 2)

    def test_update_state_raises_media_row_missing_when_the_row_is_gone(self):
        """行没了要抛 MediaRowMissing, 不能退化成 AttributeError.

        progress.py 只接住 (SQLAlchemyError, OSError, MediaRowMissing); 若 add/commit 回退
        成老写法 (session.add(self) 重插), 行不存在时就变成 AttributeError 逃出
        MediaStateProgress.run -> 读取线程静默死掉, 进度永远冻结.
        """
        from src.models._session import session
        from src.models.media import Base, MediaRowMissing

        with session(Base.metadata) as s:
            s.query(Media).filter_by(md5=self.md5).delete()
            s.commit()

        with self.assertRaises(MediaRowMissing):
            self.model.update_state('compress', StateChoices.finished)
